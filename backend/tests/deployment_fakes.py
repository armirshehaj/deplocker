"""Stand-ins for the Git, Docker and Caddy services, which let tests of the deployment
pipeline and of the `deplocker` commands run without a repository, a Docker
daemon or Caddy. A `Gate` holds them at the start of a phase, so a test can look at the
deployment or cancel it meanwhile, and `fail_at` has them fail in a phase with
the error the real service raises there."""

import asyncio
import secrets
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path

from app.schemas.deployments import DeploymentStatus
from app.services.caddy import CaddyService, CaddyUnavailableError, Route
from app.services.docker import (
    BuildError,
    Container,
    ContainerNameTakenError,
    ContainerNotServingError,
    DaemonError,
    DockerService,
    DockerUnavailableError,
    Image,
    ImageNotFoundError,
    ResourceLimits,
)
from app.services.git import BranchNotFoundError, Commit, GitService
from app.utils.docker.names import ContainerRole, container_name
from app.utils.docker.stats import ContainerStats

# The lines every fake build writes
BUILD_OUTPUT = ["#1 [internal] load build definition from Dockerfile", "#2 DONE 0.1s"]

# The commit every fake clone checks out
COMMIT = Commit(
    hash="9c1e4b7a2f8d3e6c5b0a9f8e7d6c5b4a3f2e1d0c",
    subject="Serve the shop over HTTPS",
)


# What every fake container uses
STATS = ContainerStats(
    cpus_used=0.125,
    memory_used_mb=48.5,
    network_received_mb=1.25,
    network_sent_mb=0.75,
)


@dataclass
class Gate:
    """Holds the fake services the first time they reach the start of `phase`,
    if any, until the test opens it: `reached` is set once a service gets there,
    which then waits for `opened`. The fakes reach the deploying phase as they
    start the new version, after the phase's restore."""

    phase: DeploymentStatus | None = None
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    opened: asyncio.Event = field(default_factory=asyncio.Event)

    async def enter(self, phase: DeploymentStatus) -> None:
        if phase is self.phase and not self.reached.is_set():
            self.reached.set()
            await self.opened.wait()


class FakeGitService(GitService):
    """Clones nothing: writes a Dockerfile where the clone goes, and reports
    `COMMIT` as checked out. It finds the Dockerfile as the real service does."""

    def __init__(
        self, gate: Gate | None = None, fail_at: DeploymentStatus | None = None
    ) -> None:
        super().__init__()
        self.gate = gate or Gate()
        self.fail_at = fail_at

    async def clone_repository(
        self, url: str, branch: str, destination: Path, depth: int = 1
    ) -> Path:
        await self.gate.enter(DeploymentStatus.CLONING)
        if self.fail_at is DeploymentStatus.CLONING:
            raise BranchNotFoundError(f"Branch '{branch}' not found in the repository")
        destination.mkdir(parents=True)
        (destination / "Dockerfile").write_text("FROM busybox:1.36\n")
        return destination

    async def read_head_commit(self, repository: Path) -> Commit:
        return COMMIT


@dataclass(frozen=True)
class FakeContainer:
    """A container the fake Docker service runs, with what it was started with."""

    id: str
    image: str
    environment: dict[str, str]
    limits: ResourceLimits


class FakeDockerService(DockerService):
    """Builds and runs nothing: records the images it builds, each build writing
    `BUILD_OUTPUT`, the containers it runs by name, each of which serves at once,
    and the ports it probes them on. It reaches no daemon: it finds, renames and
    removes containers in its records, so the real switch and restore run on
    them. `history` lists what it does to them, in order: each run, probe,
    rename and removal, with the containers' names. While `unreachable`, it
    reports neither a daemon version nor statistics, as when the daemon does not
    run."""

    def __init__(
        self, gate: Gate | None = None, fail_at: DeploymentStatus | None = None
    ) -> None:
        self.gate = gate or Gate()
        self.fail_at = fail_at
        self.images: list[str] = []
        self.containers: dict[str, FakeContainer] = {}
        self.probed_ports: list[int] = []
        self.history: list[tuple[str, ...]] = []
        self.unreachable = False

    async def daemon_version(self) -> str:
        if self.unreachable:
            raise DockerUnavailableError("Connection refused")
        return "29.10.0"

    async def container_stats(self, application_id: uuid.UUID) -> ContainerStats | None:
        if self.unreachable:
            raise DockerUnavailableError("Connection refused")
        if container_name(application_id) not in self.containers:
            return None
        return STATS

    async def build_image(
        self,
        context: Path,
        dockerfile: Path,
        tag: str,
        on_output: Callable[[str], Awaitable[None]] | None = None,
    ) -> Image:
        await self.gate.enter(DeploymentStatus.BUILDING)
        if on_output is not None:
            for line in BUILD_OUTPUT:
                await on_output(line)
        if self.fail_at is DeploymentStatus.BUILDING:
            raise BuildError("Build failed with exit status 1", [])
        self.images.append(tag)
        return Image(tag=tag, id=f"sha256:{secrets.token_hex(32)}")

    async def run_container(
        self,
        application_id: uuid.UUID,
        image: str,
        environment: Mapping[str, str],
        limits: ResourceLimits,
        role: ContainerRole = ContainerRole.CURRENT,
    ) -> Container:
        await self.gate.enter(DeploymentStatus.DEPLOYING)
        if self.fail_at is DeploymentStatus.DEPLOYING:
            raise ImageNotFoundError(f"Image {image} does not exist")
        name = container_name(application_id, role)
        if name in self.containers:
            raise ContainerNameTakenError(f"Container {name} already exists")
        container = FakeContainer(
            id=secrets.token_hex(32),
            image=image,
            environment=dict(environment),
            limits=limits,
        )
        self.containers[name] = container
        self.history.append(("run", name))
        return Container(id=container.id, name=name)

    async def wait_until_serving(
        self,
        application_id: uuid.UUID,
        port: int,
        role: ContainerRole = ContainerRole.CURRENT,
    ) -> None:
        await self.gate.enter(DeploymentStatus.HEALTH_CHECKING)
        self.probed_ports.append(port)
        name = container_name(application_id, role)
        self.history.append(("probe", name))
        if self.fail_at is DeploymentStatus.HEALTH_CHECKING:
            raise ContainerNotServingError(
                f"Container {name} exited with code 1 before accepting connections "
                f"on port {port}"
            )
        if name not in self.containers:
            raise ContainerNotServingError(f"Container {name} does not exist")

    async def _container_id(self, name: str) -> str | None:
        container = self.containers.get(name)
        return None if container is None else container.id

    async def _rename(self, name: str, new_name: str) -> None:
        if name not in self.containers:
            raise DaemonError(HTTPStatus.NOT_FOUND, f"No such container: {name}")
        if new_name in self.containers:
            raise DaemonError(
                HTTPStatus.CONFLICT,
                f'Conflict. The container name "/{new_name}" is already in use',
            )
        self.containers[new_name] = self.containers.pop(name)
        self.history.append(("rename", name, new_name))

    async def _remove(self, name: str) -> bool:
        if self.containers.pop(name, None) is None:
            return False
        self.history.append(("remove", name))
        return True


class FakeCaddyService(CaddyService):
    """Holds the applications' routes in memory. While `unreachable`, every call
    fails as when Caddy does not run."""

    def __init__(self, *routes: Route) -> None:
        self.routes = {route.application_id: route for route in routes}
        self.unreachable = False

    async def find_route(self, application_id: uuid.UUID) -> Route | None:
        self._reach()
        return self.routes.get(application_id)

    async def list_routes(self) -> list[Route]:
        self._reach()
        return list(self.routes.values())

    async def add_route(self, route: Route) -> None:
        self._reach()
        self.routes[route.application_id] = route

    async def remove_route(self, application_id: uuid.UUID) -> bool:
        self._reach()
        return self.routes.pop(application_id, None) is not None

    def _reach(self) -> None:
        if self.unreachable:
            raise CaddyUnavailableError("Connection refused")
