import asyncio
import contextlib
import time
import uuid
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any

import aiodocker
import httpx
import pytest

from app.core.conf import settings
from app.services.docker import (
    APPLICATION_LABEL,
    ContainerNameTakenError,
    ContainerNotServingError,
    ContainerState,
    ContainerStatus,
    DaemonError,
    DockerService,
    ImageNotFoundError,
    ResourceLimits,
)
from app.utils.docker.names import ContainerRole, container_name

pytestmark = [pytest.mark.docker, pytest.mark.anyio]

# A web server answering on port 8000 with a page of its own, which says when it
# starts serving
WEB_SERVER = """\
FROM busybox:1.36
RUN mkdir /www && echo hello from deplocker > /www/index.html
CMD ["sh", "-c", "echo serving on port 8000; exec httpd -f -p 8000 -h /www"]
"""

# A web server answering on port 8000 with the page its PAGE variable holds
SERVES_ITS_PAGE = """\
FROM busybox:1.36
CMD ["sh", "-c", "mkdir /www && echo $PAGE > /www/index.html && exec httpd -f -p 8000 -h /www"]
"""

# A process that exits on SIGTERM, and says when it listens for it
EXITS_ON_SIGTERM = """\
FROM busybox:1.36
CMD ["sh", "-c", "trap 'exit 0' TERM; echo ready; while true; do sleep 0.1; done"]
"""

# A process that writes 50 numbered lines, then waits
WRITES_LINES = """\
FROM busybox:1.36
CMD ["sh", "-c", "for i in $(seq 1 50); do echo line $i; done; sleep 300"]
"""

# A process that fails as soon as it starts
FAILS = """\
FROM busybox:1.36
CMD ["sh", "-c", "exit 3"]
"""

# A web server that exits once before it serves: its restart policy starts it
# again, and the file its first run leaves makes the second one serve
EXITS_ONCE_THEN_SERVES = """\
FROM busybox:1.36
RUN mkdir /www && echo hello from deplocker > /www/index.html
CMD ["sh", "-c", "[ -e /ran ] && exec httpd -f -p 8000 -h /www; touch /ran; sleep 1; exit 3"]
"""

# A process that ignores SIGTERM: a container's first process receives no signal
# it has no handler for
IGNORES_SIGTERM = """\
FROM busybox:1.36
CMD ["sleep", "300"]
"""

# A process that holds 10 MB in memory and writes a file of 40 MB, which the
# kernel caches, then says so and takes all the CPU it is given
KEEPS_BUSY = """\
FROM busybox:1.36
CMD ["sh", "-c", "dd if=/dev/zero of=/dev/shm/held bs=1M count=10; dd if=/dev/zero of=/file bs=1M count=40; echo busy; while :; do :; done"]
"""

# A web server answering on port 8000 with a page of 2 MB
SERVES_2_MB = """\
FROM busybox:1.36
RUN mkdir /www && head -c 2097152 /dev/zero | tr '\\0' x > /www/index.html
CMD ["httpd", "-f", "-p", "8000", "-h", "/www"]
"""

LIMITS = ResourceLimits(memory_mb=64, cpus=0.5)


@pytest.fixture
async def web_server(build: Callable[[str], Awaitable[str]]) -> str:
    """The tag of a web server's image."""
    return await build(WEB_SERVER)


async def inspect(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    role: ContainerRole = ContainerRole.CURRENT,
) -> Any:
    """What the daemon reports of an application's container in `role`."""
    name = container_name(application_id, role)
    return await docker.containers.container(name).show()


async def containers_by_role(
    docker: aiodocker.Docker, application_id: uuid.UUID
) -> dict[ContainerRole, tuple[str, str]]:
    """The id and start time of each container the application has, by role."""
    found = {}
    for role in ContainerRole:
        try:
            attributes = await inspect(docker, application_id, role)
        except aiodocker.DockerError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            continue
        found[role] = (attributes["Id"], attributes["State"]["StartedAt"])
    return found


async def fetch(url: str) -> str:
    """The page at `url`, asked for again while the server starts up."""
    async with httpx.AsyncClient() as client:
        for _ in range(50):
            with contextlib.suppress(httpx.TransportError):
                return (await client.get(url)).text
            await asyncio.sleep(0.1)
    raise AssertionError(f"{url} never answered")


async def test_lifecycle_of_an_application_container(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker, stop_timeout=1)

    container = await service.run_container(application_id, web_server, {}, LIMITS)
    status = await service.container_status(application_id)
    page = await fetch(f"http://{container.name}:8000/")
    tail = await service.container_logs(application_id, 10)
    removed = await service.remove_container(application_id)

    assert status.state is ContainerState.RUNNING
    assert page == "hello from deplocker\n"
    assert tail == ["serving on port 8000"]
    assert removed
    assert (
        await service.container_status(application_id)
    ).state is ContainerState.MISSING


async def test_container_answers_by_name_on_the_network(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    container = await DockerService(docker).run_container(
        application_id, web_server, {}, LIMITS
    )

    assert container.name == container_name(application_id)
    assert await fetch(f"http://{container.name}:8000/") == "hello from deplocker\n"


async def test_container_is_reachable_on_the_network_alone(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    container = await DockerService(docker).run_container(
        application_id, web_server, {"GREETING": "hello"}, LIMITS
    )

    attributes = await docker.containers.container(container.id).show()
    assert not attributes["HostConfig"]["PortBindings"]
    assert not attributes["HostConfig"]["PublishAllPorts"]
    assert list(attributes["NetworkSettings"]["Networks"]) == [settings.DOCKER_NETWORK]
    assert "GREETING=hello" in attributes["Config"]["Env"]
    assert attributes["Config"]["Labels"][APPLICATION_LABEL] == str(application_id)


async def test_container_within_its_limits(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    container = await DockerService(docker).run_container(
        application_id, web_server, {}, LIMITS
    )

    attributes = await docker.containers.container(container.id).show()
    host_config = attributes["HostConfig"]
    assert host_config["Memory"] == 64 * 1024 * 1024
    # No swap beyond the memory limit
    assert host_config["MemorySwap"] == host_config["Memory"]
    assert host_config["NanoCpus"] == 500_000_000


async def test_second_container_for_an_application(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    await service.run_container(application_id, web_server, {}, LIMITS)

    with pytest.raises(ContainerNameTakenError):
        await service.run_container(application_id, web_server, {}, LIMITS)


async def test_container_of_a_missing_image(
    docker: aiodocker.Docker, application_id: uuid.UUID
) -> None:
    with pytest.raises(ImageNotFoundError):
        await DockerService(docker).run_container(
            application_id, "deplocker-test-missing:latest", {}, LIMITS
        )

    with pytest.raises(aiodocker.DockerError, match="No such container"):
        await inspect(docker, application_id)


async def test_stop_lets_the_container_exit_on_its_signal(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker, stop_timeout=10)
    await service.run_container(
        application_id, await build(EXITS_ON_SIGTERM), {}, LIMITS
    )
    container = docker.containers.container(container_name(application_id))
    for _ in range(50):
        if "ready" in "".join(await container.log(stdout=True)):
            break
        await asyncio.sleep(0.1)

    started = time.monotonic()
    assert await service.stop_container(application_id)

    assert time.monotonic() - started < 5
    state = (await inspect(docker, application_id))["State"]
    assert state["Status"] == "exited"
    assert state["ExitCode"] == 0


async def test_stop_kills_a_container_past_its_grace_period(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker, stop_timeout=1)
    await service.run_container(
        application_id, await build(IGNORES_SIGTERM), {}, LIMITS
    )

    started = time.monotonic()
    assert await service.stop_container(application_id)

    assert time.monotonic() - started >= 1
    # 128 plus the number of SIGKILL
    assert (await inspect(docker, application_id))["State"]["ExitCode"] == 137


async def test_remove_container(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker, stop_timeout=1)
    await service.run_container(application_id, web_server, {}, LIMITS)

    assert await service.remove_container(application_id)

    with pytest.raises(aiodocker.DockerError, match="No such container"):
        await inspect(docker, application_id)


async def test_stop_and_remove_without_a_container(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
) -> None:
    service = DockerService(docker)

    assert not await service.stop_container(application_id)
    assert not await service.remove_container(application_id)


async def test_status_of_a_running_container(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    await service.run_container(application_id, web_server, {}, LIMITS)

    assert await service.container_status(application_id) == ContainerStatus(
        ContainerState.RUNNING
    )


async def test_status_of_a_stopped_container(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker, stop_timeout=0)
    await service.run_container(
        application_id, await build(IGNORES_SIGTERM), {}, LIMITS
    )
    await service.stop_container(application_id)

    assert await service.container_status(application_id) == ContainerStatus(
        ContainerState.STOPPED, exit_code=137
    )


async def test_status_of_a_crashing_container(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    await service.run_container(application_id, await build(FAILS), {}, LIMITS)

    for _ in range(100):
        status = await service.container_status(application_id)
        if status.state is ContainerState.RESTARTING:
            break
        await asyncio.sleep(0.1)

    assert status.state is ContainerState.RESTARTING
    assert status.exit_code == 3


async def test_status_without_a_container(
    docker: aiodocker.Docker, application_id: uuid.UUID
) -> None:
    assert await DockerService(docker).container_status(
        application_id
    ) == ContainerStatus(ContainerState.MISSING)


async def test_stats_of_a_busy_container(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    await service.run_container(application_id, await build(KEEPS_BUSY), {}, LIMITS)
    async with asyncio.timeout(30):
        while (await service.container_logs(application_id, 1)) != ["busy"]:
            await asyncio.sleep(0.1)

    stats = await service.container_stats(application_id)

    assert stats is not None
    # All of its limit, half a CPU
    assert stats.cpus_used == pytest.approx(0.5, abs=0.15)
    # What it holds, without the cached file, which would make it over 50
    assert 10 <= stats.memory_used_mb < 30


async def test_stats_count_what_a_container_sends(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    container = await service.run_container(
        application_id, await build(SERVES_2_MB), {}, LIMITS
    )
    await fetch(f"http://{container.name}:8000/")

    stats = await service.container_stats(application_id)

    assert stats is not None
    assert 2 <= stats.network_sent_mb < 2.5
    assert 0 < stats.network_received_mb < 0.5


async def test_no_stats_without_a_running_container(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker, stop_timeout=0)
    assert await service.container_stats(application_id) is None

    await service.run_container(application_id, web_server, {}, LIMITS)
    await service.stop_container(application_id)

    assert await service.container_stats(application_id) is None


async def test_log_tail(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    await service.run_container(application_id, await build(WRITES_LINES), {}, LIMITS)

    for _ in range(50):
        tail = await service.container_logs(application_id, 5)
        if tail and tail[-1] == "line 50":
            break
        await asyncio.sleep(0.1)

    assert tail == [f"line {number}" for number in range(46, 51)]


async def test_log_tail_without_a_container(
    docker: aiodocker.Docker, application_id: uuid.UUID
) -> None:
    assert await DockerService(docker).container_logs(application_id, 5) is None


async def test_wait_for_a_container_that_serves(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    container = await service.run_container(application_id, web_server, {}, LIMITS)

    await service.wait_until_serving(application_id, 8000)

    async with httpx.AsyncClient() as client:
        page = await client.get(f"http://{container.name}:8000/")
    assert page.text == "hello from deplocker\n"


async def test_wait_for_a_container_that_exits(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker, health_check_timeout=30)
    await service.run_container(application_id, await build(FAILS), {}, LIMITS)

    started = time.monotonic()
    with pytest.raises(
        ContainerNotServingError,
        match=f"Container {container_name(application_id)} exited",
    ):
        await service.wait_until_serving(application_id, 8000)

    # At once, not after the timeout
    assert time.monotonic() - started < 5


async def test_next_version_beside_the_one_that_serves(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    image = await build(SERVES_ITS_PAGE)
    serving = await service.run_container(
        application_id, image, {"PAGE": "serving version"}, LIMITS
    )

    next_version = await service.run_container(
        application_id,
        image,
        {"PAGE": "next version"},
        LIMITS,
        role=ContainerRole.NEXT,
    )
    await service.wait_until_serving(application_id, 8000, role=ContainerRole.NEXT)

    assert next_version.name == f"{serving.name}-next"
    assert await fetch(f"http://{serving.name}:8000/") == "serving version\n"
    assert await fetch(f"http://{next_version.name}:8000/") == "next version\n"


async def test_wait_for_a_next_version_that_exits(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    web_server: str,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker, health_check_timeout=30)
    await service.run_container(application_id, web_server, {}, LIMITS)
    await service.run_container(
        application_id, await build(FAILS), {}, LIMITS, role=ContainerRole.NEXT
    )

    started = time.monotonic()
    with pytest.raises(
        ContainerNotServingError,
        match=f"Container {container_name(application_id)}-next exited",
    ):
        await service.wait_until_serving(application_id, 8000, role=ContainerRole.NEXT)

    # At once, though the container that serves accepts connections
    assert time.monotonic() - started < 5


async def test_switch_hands_the_name_to_the_next_version(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    image = await build(SERVES_ITS_PAGE)
    serving = await service.run_container(
        application_id, image, {"PAGE": "serving version"}, LIMITS
    )
    next_version = await service.run_container(
        application_id,
        image,
        {"PAGE": "next version"},
        LIMITS,
        role=ContainerRole.NEXT,
    )
    await service.wait_until_serving(application_id, 8000, role=ContainerRole.NEXT)
    assert await fetch(f"http://{serving.name}:8000/") == "serving version\n"

    assert await service.switch_to_next(application_id)

    # Each request opens a new connection, which looks the name up again
    assert await fetch(f"http://{serving.name}:8000/") == "next version\n"
    assert (await inspect(docker, application_id))["Id"] == next_version.id
    previous = container_name(application_id, ContainerRole.PREVIOUS)
    assert await fetch(f"http://{previous}:8000/") == "serving version\n"
    assert (
        await service.container_status(application_id, ContainerRole.NEXT)
    ).state is ContainerState.MISSING


async def test_switch_without_a_serving_container(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    next_version = await service.run_container(
        application_id, web_server, {}, LIMITS, role=ContainerRole.NEXT
    )

    assert not await service.switch_to_next(application_id)

    assert (await inspect(docker, application_id))["Id"] == next_version.id
    assert (
        await fetch(f"http://{container_name(application_id)}:8000/")
        == "hello from deplocker\n"
    )
    assert (
        await service.container_status(application_id, ContainerRole.PREVIOUS)
    ).state is ContainerState.MISSING


async def test_switch_without_a_next_version(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    serving = await service.run_container(application_id, web_server, {}, LIMITS)

    with pytest.raises(
        DaemonError, match=f"No such container: {container_name(application_id)}-next"
    ):
        await service.switch_to_next(application_id)

    assert (await inspect(docker, application_id))["Id"] == serving.id
    assert await fetch(f"http://{serving.name}:8000/") == "hello from deplocker\n"
    assert (
        await service.container_status(application_id, ContainerRole.PREVIOUS)
    ).state is ContainerState.MISSING


async def test_switch_while_the_previous_version_is_still_there(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    containers = {
        role: await service.run_container(
            application_id, web_server, {}, LIMITS, role=role
        )
        for role in ContainerRole
    }

    with pytest.raises(DaemonError) as raised:
        await service.switch_to_next(application_id)

    assert raised.value.status == HTTPStatus.CONFLICT
    for role, container in containers.items():
        assert (await inspect(docker, application_id, role))["Id"] == container.id


async def test_switch_leaves_a_previous_version_where_it_is(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    previous = await service.run_container(
        application_id, web_server, {}, LIMITS, role=ContainerRole.PREVIOUS
    )

    with pytest.raises(
        DaemonError, match=f"No such container: {container_name(application_id)}-next"
    ) as raised:
        await service.switch_to_next(application_id)

    assert raised.value.status == HTTPStatus.NOT_FOUND
    left_aside = await inspect(docker, application_id, ContainerRole.PREVIOUS)
    assert left_aside["Id"] == previous.id
    assert (
        await service.container_status(application_id)
    ).state is ContainerState.MISSING


# The roles, as the restore cases below name them
CURRENT = ContainerRole.CURRENT
NEXT = ContainerRole.NEXT
PREVIOUS = ContainerRole.PREVIOUS


@pytest.mark.parametrize(
    ("staged", "recorded", "serving"),
    [
        pytest.param(
            [CURRENT, NEXT], CURRENT, CURRENT, id="recorded under the name, and next"
        ),
        pytest.param(
            [PREVIOUS, NEXT], PREVIOUS, PREVIOUS, id="previous and next, none named"
        ),
        pytest.param(
            [PREVIOUS, NEXT],
            None,
            PREVIOUS,
            id="previous and next, none named, none recorded",
        ),
        pytest.param(
            [CURRENT, PREVIOUS],
            PREVIOUS,
            PREVIOUS,
            id="unrecorded under the name, and previous",
        ),
        pytest.param(
            [CURRENT, PREVIOUS],
            CURRENT,
            CURRENT,
            id="recorded under the name, and previous",
        ),
        pytest.param([NEXT], None, None, id="next alone"),
        pytest.param([CURRENT], None, CURRENT, id="unrecorded under the name alone"),
        pytest.param([PREVIOUS], PREVIOUS, PREVIOUS, id="previous alone, none named"),
    ],
)
async def test_restore(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
    staged: list[ContainerRole],
    recorded: ContainerRole | None,
    serving: ContainerRole | None,
) -> None:
    service = DockerService(docker, stop_timeout=1)
    image = await build(SERVES_ITS_PAGE)
    # Each container serves a page named after the role it is started in
    started = {
        role: await service.run_container(
            application_id, image, {"PAGE": role.name}, LIMITS, role=role
        )
        for role in staged
    }
    recorded_id = None if recorded is None else started[recorded].id

    holder = await service.restore_containers(application_id, recorded_id)

    restored = await containers_by_role(docker, application_id)
    if serving is None:
        assert holder is None
        assert restored == {}
    else:
        assert holder == started[serving].id
        assert list(restored) == [CURRENT]
        assert restored[CURRENT][0] == holder
        page = await fetch(f"http://{container_name(application_id)}:8000/")
        assert page == f"{serving.name}\n"

    # A second restore changes nothing
    assert await service.restore_containers(application_id, recorded_id) == holder
    assert await containers_by_role(docker, application_id) == restored


async def test_restore_of_a_clean_application(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    container = await service.run_container(application_id, web_server, {}, LIMITS)
    before = await containers_by_role(docker, application_id)

    assert await service.restore_containers(application_id, container.id) == (
        container.id
    )

    assert await containers_by_role(docker, application_id) == before


async def test_restore_beside_both_a_next_and_a_previous_version(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker)
    started = {
        role: await service.run_container(
            application_id, web_server, {}, LIMITS, role=role
        )
        for role in ContainerRole
    }
    before = await containers_by_role(docker, application_id)

    with pytest.raises(DaemonError) as raised:
        await service.restore_containers(application_id, started[PREVIOUS].id)

    assert raised.value.status == HTTPStatus.CONFLICT
    assert await containers_by_role(docker, application_id) == before


async def test_wait_for_a_container_that_restarts_before_serving(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker)
    await service.run_container(
        application_id, await build(EXITS_ONCE_THEN_SERVES), {}, LIMITS
    )
    # Running again, as the restart policy started it
    for _ in range(100):
        status = await service.container_status(application_id)
        if status.state is ContainerState.RUNNING and status.restart_count == 1:
            break
        await asyncio.sleep(0.1)

    with pytest.raises(
        ContainerNotServingError,
        match="exited and restarted before accepting connections on port 8000",
    ):
        await service.wait_until_serving(application_id, 8000)


async def test_wait_for_a_stopped_container(
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    service = DockerService(docker, stop_timeout=0)
    await service.run_container(
        application_id, await build(IGNORES_SIGTERM), {}, LIMITS
    )
    await service.stop_container(application_id)

    with pytest.raises(
        ContainerNotServingError,
        match="exited with code 137 before accepting connections on port 8000",
    ):
        await service.wait_until_serving(application_id, 8000)


async def test_wait_for_a_port_nothing_listens_on(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    service = DockerService(docker, health_check_timeout=1)
    await service.run_container(application_id, web_server, {}, LIMITS)

    started = time.monotonic()
    with pytest.raises(
        ContainerNotServingError,
        match="did not accept connections on port 9000 within 1s: Connection refused",
    ):
        await service.wait_until_serving(application_id, 9000)

    assert time.monotonic() - started >= 1


async def test_wait_for_a_container_off_the_network(
    docker: aiodocker.Docker, application_id: uuid.UUID, web_server: str
) -> None:
    # On Docker's default network, which the tests' container has not joined
    service = DockerService(docker, network="bridge", health_check_timeout=1)
    await service.run_container(application_id, web_server, {}, LIMITS)

    with pytest.raises(
        ContainerNotServingError,
        match="within 1s: Name does not resolve",
    ):
        await service.wait_until_serving(application_id, 8000)


async def test_wait_without_a_container(
    docker: aiodocker.Docker, application_id: uuid.UUID
) -> None:
    with pytest.raises(ContainerNotServingError, match="does not exist"):
        await DockerService(docker).wait_until_serving(application_id, 8000)
