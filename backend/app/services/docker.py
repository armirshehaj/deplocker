import asyncio
import contextlib
import os
import signal
import socket
import tempfile
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

import aiodocker
import aiohttp
from aiodocker.containers import DockerContainer

from app.core.conf import settings
from app.utils.docker.names import ContainerRole, container_name
from app.utils.docker.stats import ContainerStats, read_stats

if TYPE_CHECKING:
    from aiodocker.types import JSONObject

# How many of a build's last lines of output its error carries
BUILD_OUTPUT_TAIL_LINES = 20

# Marks each container the platform runs with the application it serves
APPLICATION_LABEL = "deplocker.application"

# The most lines of a container's output a log tail returns
LOG_TAIL_MAX_LINES = 1000

# The status of aiodocker's error for a daemon it cannot connect to
UNREACHABLE_STATUS = 900

# How long the daemon may take to answer a call, beyond any grace period the call
# waits out
DAEMON_TIMEOUT_SECONDS = 60

# How long the health check waits before it looks again at a container that does
# not accept connections yet, and how long one attempt to connect may take
HEALTH_CHECK_INTERVAL_SECONDS = 0.25
CONNECT_TIMEOUT_SECONDS = 1


class DockerError(Exception):
    """The Docker daemon could not carry out an operation."""


class DaemonError(DockerError):
    """The Docker daemon refused an operation, answering with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class DockerUnavailableError(DockerError):
    """The Docker daemon cannot be reached."""

    def __init__(self, reason: object) -> None:
        super().__init__(f"Docker daemon is unreachable: {reason}")


class NetworkNotFoundError(DockerError):
    """The network the deployed applications join does not exist."""


class BuildError(DockerError):
    """An image could not be built from its Dockerfile."""

    def __init__(self, message: str, output_tail: Sequence[str]) -> None:
        super().__init__(message)
        self.output_tail = list(output_tail)


class BuildTimeoutError(BuildError):
    """The build took longer than it is allowed."""


class ImageNotFoundError(DockerError):
    """The daemon holds no image of the given name."""


class ContainerNameTakenError(DockerError):
    """The application already has a container in that role."""


class ContainerNotServingError(DockerError):
    """An application's container did not accept connections on its port."""


@dataclass(frozen=True)
class Image:
    """An image the daemon holds."""

    tag: str
    id: str


@dataclass(frozen=True)
class ResourceLimits:
    """The resources a container may use: memory in MB, and a number of the
    host's CPUs."""

    memory_mb: int
    cpus: float


@dataclass(frozen=True)
class Container:
    """A container the daemon runs."""

    id: str
    name: str


class ContainerState(Enum):
    """Where an application's container stands."""

    RUNNING = "running"
    # Exited, and about to start again under its restart policy
    RESTARTING = "restarting"
    STOPPED = "stopped"
    MISSING = "missing"


# The platform's reading of each state Docker reports for a container
DOCKER_STATES = {
    "created": ContainerState.STOPPED,
    "running": ContainerState.RUNNING,
    "paused": ContainerState.STOPPED,
    "restarting": ContainerState.RESTARTING,
    "removing": ContainerState.STOPPED,
    "exited": ContainerState.STOPPED,
    "dead": ContainerState.STOPPED,
}


@dataclass(frozen=True)
class ContainerStatus:
    """An application's container as the daemon reports it: its state, the exit
    code of its last run once that run has ended, and how many times its
    restart policy has started it again."""

    state: ContainerState
    exit_code: int | None = None
    restart_count: int = 0


class DockerService:
    """Builds images and runs containers on the host's Docker daemon, which
    `client` reaches."""

    def __init__(
        self,
        client: aiodocker.Docker,
        network: str = settings.DOCKER_NETWORK,
        build_timeout: float = settings.DOCKER_BUILD_TIMEOUT_SECONDS,
        stop_timeout: int = settings.DOCKER_STOP_TIMEOUT_SECONDS,
        health_check_timeout: float = settings.DOCKER_HEALTH_CHECK_TIMEOUT_SECONDS,
        daemon_timeout: float = DAEMON_TIMEOUT_SECONDS,
    ) -> None:
        self.client = client
        self.network = network
        self.build_timeout = build_timeout
        self.stop_timeout = stop_timeout
        self.health_check_timeout = health_check_timeout
        self.daemon_timeout = daemon_timeout

    async def daemon_version(self) -> str:
        """The version of the daemon the platform builds and runs on."""
        version = await self._call(self.client.version())
        return str(version["Version"])

    async def ensure_network(self) -> None:
        """Checks that the network the deployed applications join exists. Raises
        NetworkNotFoundError when it does not."""
        try:
            await self._call(self.client.networks.get(self.network))
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            raise NetworkNotFoundError(
                f"Docker network {self.network} does not exist; "
                "`docker compose up` creates it"
            ) from error

    async def build_image(
        self,
        context: Path,
        dockerfile: Path,
        tag: str,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> Image:
        """Builds `dockerfile` with BuildKit, on the files under `context`, into an
        image tagged `tag`. Each line of the build's output goes to `on_output` as
        it arrives.

        Raises BuildError when the build fails, and BuildTimeoutError when it
        outlasts `build_timeout`; both carry the build's last lines of output."""
        tail: deque[str] = deque(maxlen=BUILD_OUTPUT_TAIL_LINES)
        with tempfile.TemporaryDirectory(prefix="deplocker-build-") as scratch:
            id_file = Path(scratch) / "image-id"
            try:
                async with asyncio.timeout(self.build_timeout):
                    status = await self._build(
                        [
                            "--file",
                            str(dockerfile),
                            "--tag",
                            tag,
                            "--iidfile",
                            str(id_file),
                            str(context),
                        ],
                        tail,
                        on_output,
                    )
            except TimeoutError as error:
                raise BuildTimeoutError(
                    f"Build took longer than {self.build_timeout:g}s", tail
                ) from error
            if status != 0:
                raise BuildError(f"Build failed with exit status {status}", tail)
            return Image(tag=tag, id=id_file.read_text().strip())

    async def run_container(
        self,
        application_id: uuid.UUID,
        image: str,
        environment: Mapping[str, str],
        limits: ResourceLimits,
        role: ContainerRole = ContainerRole.CURRENT,
    ) -> Container:
        """Starts an application's container in `role` from `image`, with
        `environment` as its environment variables, using no more than `limits`.
        It joins the deployed applications' network under the container name of
        `role` and publishes no port on the host, so it is reachable on that
        network alone.

        Raises ImageNotFoundError when the daemon holds no `image`, and
        ContainerNameTakenError when the application already has a container in
        `role`."""
        name = container_name(application_id, role)
        memory = limits.memory_mb * 1024 * 1024
        config: JSONObject = {
            "Image": image,
            "Env": [f"{variable}={value}" for variable, value in environment.items()],
            "Labels": {APPLICATION_LABEL: str(application_id)},
            "HostConfig": {
                "NetworkMode": self.network,
                # Back after a crash or a restart of the daemon, unless stopped
                "RestartPolicy": {"Name": "unless-stopped"},
                "Memory": memory,
                # The same as the memory limit, so no swap is added beyond it
                "MemorySwap": memory,
                "NanoCpus": round(limits.cpus * 1_000_000_000),
            },
        }

        async def run() -> DockerContainer:
            # Created, then started: containers.run would pull an image it cannot
            # find, from a registry that never holds the platform's images
            container = await self.client.containers.create(config, name=name)
            try:
                await container.start()
            except BaseException:
                await container.delete(force=True)
                raise
            return container

        try:
            container = await self._call(run())
        except DaemonError as error:
            if error.status == HTTPStatus.NOT_FOUND:
                raise ImageNotFoundError(f"Image {image} does not exist") from error
            if error.status == HTTPStatus.CONFLICT:
                raise ContainerNameTakenError(
                    f"Container {name} already exists"
                ) from error
            raise
        return Container(id=container.id, name=name)

    async def stop_container(self, application_id: uuid.UUID) -> bool:
        """Stops an application's container: it receives its stop signal, SIGTERM
        unless its image names another, and is killed if it has not exited
        `stop_timeout` seconds later. Returns whether the application had a
        container."""
        container = self._container(application_id)
        return await self._on_container(
            container.stop(t=self.stop_timeout), grace=self.stop_timeout
        )

    async def remove_container(self, application_id: uuid.UUID) -> bool:
        """Stops an application's container as `stop_container` does, then removes
        it. Returns whether the application had a container; one already gone is
        not an error."""
        return await self._remove(container_name(application_id))

    async def container_status(
        self, application_id: uuid.UUID, role: ContainerRole = ContainerRole.CURRENT
    ) -> ContainerStatus:
        """The status of an application's container in `role`, whose state is
        MISSING when the application has none."""
        try:
            attributes = await self._call(self._container(application_id, role).show())
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return ContainerStatus(ContainerState.MISSING)
        state = DOCKER_STATES[attributes["State"]["Status"]]
        return ContainerStatus(
            state=state,
            exit_code=(
                None
                if state is ContainerState.RUNNING
                else int(attributes["State"]["ExitCode"])
            ),
            restart_count=int(attributes["RestartCount"]),
        )

    async def container_logs(
        self, application_id: uuid.UUID, lines: int
    ) -> list[str] | None:
        """The last `lines` lines, `LOG_TAIL_MAX_LINES` at most, that an
        application's container wrote to its output and error streams. None when
        the application has no container."""
        read = self._container(application_id).log(
            stdout=True, stderr=True, tail=max(1, min(lines, LOG_TAIL_MAX_LINES))
        )
        try:
            output = await self._call(read)
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return None
        return "".join(output).splitlines()

    async def container_stats(self, application_id: uuid.UUID) -> ContainerStats | None:
        """The CPU, memory and network an application's container uses. The daemon
        measures the CPU over a second, and answers after it. None when the
        application has no container, or one that does not run."""
        read = self._container(application_id).stats(stream=False)
        try:
            (raw,) = await self._call(read)
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return None
        return read_stats(raw)

    async def wait_until_serving(
        self,
        application_id: uuid.UUID,
        port: int,
        role: ContainerRole = ContainerRole.CURRENT,
    ) -> None:
        """Waits until an application's container in `role` accepts TCP
        connections on `port`, reaching it by name on the deployed applications'
        network.

        Raises ContainerNotServingError when the application has no container in
        `role`, when the container has exited since it started, even if its
        restart policy started it again, or when `health_check_timeout` seconds
        pass first, with the last attempt's error. The time limit counts the
        attempts alone: each call to the daemon has its own."""
        name = container_name(application_id, role)
        before_serving = f"before accepting connections on port {port}"
        deadline = time.monotonic() + self.health_check_timeout
        while True:
            status = await self.container_status(application_id, role)
            if status.state is ContainerState.MISSING:
                raise ContainerNotServingError(f"Container {name} does not exist")
            if status.state is not ContainerState.RUNNING:
                raise ContainerNotServingError(
                    f"Container {name} exited with code {status.exit_code} "
                    f"{before_serving}"
                )
            # Started again by its restart policy, which clears the exit code
            if status.restart_count > 0:
                raise ContainerNotServingError(
                    f"Container {name} exited and restarted {before_serving}"
                )
            error = await self._connection_error(name, port)
            if error is None:
                return
            if time.monotonic() >= deadline:
                raise ContainerNotServingError(
                    f"Container {name} did not accept connections on port {port} "
                    f"within {self.health_check_timeout:g}s: {error}"
                )
            await asyncio.sleep(HEALTH_CHECK_INTERVAL_SECONDS)

    async def switch_to_next(self, application_id: uuid.UUID) -> bool:
        """Hands the application's container name to its next version with two
        renames: the container that serves becomes the previous version, which
        runs on, then the next version takes the name. Returns whether a container
        served and stepped aside; without one, the next version takes the name
        alone.

        Raises DaemonError with status 404 when the application has no next
        version, and 409 when a container serves while its previous version is
        still there. When the next version cannot take the name, the container
        that stepped aside takes it back before the error is raised. When the
        daemon does not answer, the switch may be left done or half done."""
        name = container_name(application_id)
        next_version = container_name(application_id, ContainerRole.NEXT)
        previous = container_name(application_id, ContainerRole.PREVIOUS)
        try:
            await self._rename(name, previous)
            stepped_aside = True
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            stepped_aside = False
        try:
            await self._rename(next_version, name)
        except DockerError:
            if stepped_aside:
                with contextlib.suppress(DockerError):
                    await self._rename(previous, name)
            raise
        return stepped_aside

    async def restore_containers(
        self, application_id: uuid.UUID, recorded: str | None
    ) -> str | None:
        """Leaves an application one container at most, under its name: the
        previous version takes the name back unless the `recorded` container holds
        it, then the next and previous versions are removed. Returns the id of the
        container that holds the name afterwards, or None when none does.

        A container under the name that is not the recorded one makes way as the
        next version, and so is removed, when a previous version takes the name
        back; otherwise it keeps the name. The name is given back before anything
        is removed. A restore cut short by an error leaves containers the next one
        restores, and a restore of restored containers changes nothing.

        Raises DaemonError with status 409, before changing anything, when a
        container the record does not name holds the name while both a previous
        and a next version are there."""
        name = container_name(application_id)
        next_version = container_name(application_id, ContainerRole.NEXT)
        previous = container_name(application_id, ContainerRole.PREVIOUS)
        holder = await self._container_id(name)
        if holder is None or holder != recorded:
            previous_id = await self._container_id(previous)
            if previous_id is not None:
                if holder is not None:
                    await self._rename(name, next_version)
                await self._rename(previous, name)
                holder = previous_id
        await self._remove(next_version)
        await self._remove(previous)
        return holder

    def _container(
        self, application_id: uuid.UUID, role: ContainerRole = ContainerRole.CURRENT
    ) -> DockerContainer:
        """An application's container in `role`, addressed by its name, which the
        daemon looks up on each call."""
        return self.client.containers.container(container_name(application_id, role))

    async def _container_id(self, name: str) -> str | None:
        """The id of the container named `name`, or None when there is none."""
        try:
            attributes = await self._call(self.client.containers.container(name).show())
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return None
        return str(attributes["Id"])

    async def _rename(self, name: str, new_name: str) -> None:
        """Renames the container named `name` to `new_name`. Raises DaemonError,
        with status 404 when no container is named `name`, and 409 when another
        container holds `new_name`."""
        await self._call(self.client.containers.container(name).rename(new_name))

    async def _remove(self, name: str) -> bool:
        """Stops the container named `name` as `stop_container` does, then removes
        it. Returns whether it existed."""
        container = self.client.containers.container(name)

        async def remove() -> None:
            await container.stop(t=self.stop_timeout)
            await container.delete()

        return await self._on_container(remove(), grace=self.stop_timeout)

    async def _on_container(self, operation: Awaitable[None], grace: float) -> bool:
        """Awaits `operation` on an application's container as `_call` does, and
        returns whether the container existed: absent when the operation starts,
        or gone before it ends."""
        try:
            await self._call(operation, grace)
        except DaemonError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return False
        return True

    async def _build(
        self,
        arguments: list[str],
        tail: deque[str],
        on_output: Callable[[str], Awaitable[None]] | None,
    ) -> int:
        """Runs `docker buildx build`, passing each line of its output to `tail`
        and `on_output`, and returns its exit status. The build stops, with every
        process it started, when the caller is cancelled or `on_output` fails."""
        process = await asyncio.create_subprocess_exec(
            "docker",
            "buildx",
            "build",
            "--progress=plain",
            "--load",
            *arguments,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            # A process group of its own, so that the buildx plugin the command
            # starts stops along with it; the daemon cancels a build whose client
            # is gone
            start_new_session=True,
        )
        assert process.stdout is not None
        try:
            async for line in self._lines(process.stdout):
                tail.append(line)
                if on_output is not None:
                    await on_output(line)
            return await process.wait()
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            raise

    @staticmethod
    async def _lines(stream: asyncio.StreamReader) -> AsyncIterator[str]:
        """The lines `stream` carries, decoded and without their line breaks, at
        any length: StreamReader.readline fails on a line over 64 KiB."""
        pending = b""
        while chunk := await stream.read(2**16):
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                yield line.rstrip(b"\r").decode(errors="replace")
        if pending:
            yield pending.rstrip(b"\r").decode(errors="replace")

    @staticmethod
    async def _connection_error(host: str, port: int) -> str | None:
        """Why an attempt to connect to `host` on `port` failed, such as
        "Connection refused", or None when the connection opened, which is then
        closed at once."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                _, writer = await asyncio.open_connection(host, port)
        except TimeoutError:
            return "Connection timed out"
        except socket.gaierror as error:
            # The resolver's wording depends on the DNS servers behind it: an
            # unknown name may also come back as a temporary failure
            return f"Name does not resolve ({error.strerror})"
        except OSError as error:
            # asyncio words a failure of the connection itself, such as a refusal,
            # "Connect call failed"; its error number names it plainly
            if error.errno is not None and error.errno > 0:
                return os.strerror(error.errno)
            return error.strerror or str(error)
        writer.close()
        # A peer that resets the connection has still accepted it
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        return None

    async def _call[T](self, operation: Awaitable[T], grace: float = 0) -> T:
        """Awaits `operation` on the daemon, which has `daemon_timeout` seconds to
        answer beyond the `grace` period the operation waits out. Raises
        DockerUnavailableError when the daemon cannot be reached or does not answer
        in time, and DaemonError when it refuses the operation."""
        limit = self.daemon_timeout + grace
        try:
            async with asyncio.timeout(limit):
                return await operation
        except TimeoutError as error:
            raise DockerUnavailableError(f"no answer within {limit:g}s") from error
        except aiodocker.DockerError as error:
            if error.status == UNREACHABLE_STATUS:
                raise DockerUnavailableError(error.message) from error
            raise DaemonError(error.status, error.message) from error
        except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as error:
            raise DockerUnavailableError(error) from error
