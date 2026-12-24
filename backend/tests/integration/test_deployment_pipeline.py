import asyncio
import logging
import tempfile
import uuid
from http import HTTPStatus
from pathlib import Path

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app.models import ApplicationModel, DeploymentModel
from app.schemas.applications import AppStatus
from app.schemas.deployments import DeploymentStatus, LogLine
from app.services.caddy import DomainReservedError, Route
from app.services.deployment import (
    DeploymentFinishedError,
    DeploymentInProgressError,
    DeploymentService,
)
from app.services.deployment_pipeline import (
    CANCELLED,
    INTERRUPTED,
    UNEXPECTED_FAILURE,
    DeploymentPipeline,
)
from app.services.docker import DaemonError, ResourceLimits
from app.services.git import Commit
from app.utils.deployments.logs import log_path
from app.utils.deployments.progress import follow_deployment
from app.utils.docker.names import ContainerRole, container_name, image_tag
from tests.deployment_fakes import (
    BUILD_OUTPUT,
    COMMIT,
    FakeCaddyService,
    FakeDockerService,
    FakeGitService,
    Gate,
)

pytestmark = pytest.mark.anyio

# How long a test waits for the pipeline to reach a phase
REACH_TIMEOUT_SECONDS = 5

PHASES = [
    DeploymentStatus.CLONING,
    DeploymentStatus.BUILDING,
    DeploymentStatus.DEPLOYING,
    DeploymentStatus.HEALTH_CHECKING,
]

# The error a failure in each phase of the fakes records, where {image} stands for
# the tag of the image the deployment builds, {container} for the name of its new
# version's container and {port} for the application's port
FAILURES = [
    (DeploymentStatus.CLONING, "Branch 'main' not found in the repository"),
    (DeploymentStatus.BUILDING, "Build failed with exit status 1"),
    (DeploymentStatus.DEPLOYING, "Image {image} does not exist"),
    (
        DeploymentStatus.HEALTH_CHECKING,
        "Container {container} exited with code 1 before accepting connections "
        "on port {port}",
    ),
]


@pytest.fixture
def workspaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The directory the deployments' workspaces are created in."""
    path = tmp_path / "workspaces"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


async def new_deployment(
    session_factory: async_sessionmaker[AsyncSession], application_id: uuid.UUID
) -> uuid.UUID:
    async with session_factory() as session:
        deployment = await DeploymentService(session).create_deployment(application_id)
        return deployment.id


async def read_deployment(
    session_factory: async_sessionmaker[AsyncSession], deployment_id: uuid.UUID
) -> DeploymentModel:
    """The deployment as the database holds it, read in a new session."""
    async with session_factory() as session:
        return await session.get_one(DeploymentModel, deployment_id)


async def read_application(
    session_factory: async_sessionmaker[AsyncSession], application_id: uuid.UUID
) -> ApplicationModel:
    """The application as the database holds it, read in a new session."""
    async with session_factory() as session:
        return await session.get_one(ApplicationModel, application_id)


async def cancel(
    session_factory: async_sessionmaker[AsyncSession], deployment_id: uuid.UUID
) -> None:
    """Requests a deployment's cancel as a client does, in a new session."""
    async with session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        await DeploymentService(session).cancel_deployment(deployment)


def hold_the_cleanup(docker: FakeDockerService) -> tuple[asyncio.Event, asyncio.Event]:
    """Holds the first removal of a container there is, the cleanup's removal of
    the deployment's new version, until the second event returned is set; the
    first is set once that removal starts."""
    removing, release = asyncio.Event(), asyncio.Event()
    remove = docker._remove

    async def remove_once_released(name: str) -> bool:
        if name in docker.containers and not removing.is_set():
            removing.set()
            await release.wait()
        return await remove(name)

    docker._remove = remove_once_released  # type: ignore[method-assign]
    return removing, release


def hold_the_switch(docker: FakeDockerService) -> tuple[asyncio.Event, asyncio.Event]:
    """Holds the first rename, the switch's, until the second event returned is
    set; the first is set once that rename starts."""
    renaming, release = asyncio.Event(), asyncio.Event()
    rename = docker._rename

    async def rename_once_released(name: str, new_name: str) -> None:
        if not renaming.is_set():
            renaming.set()
            await release.wait()
        await rename(name, new_name)

    docker._rename = rename_once_released  # type: ignore[method-assign]
    return renaming, release


async def start(
    docker: FakeDockerService, application_id: uuid.UUID, role: ContainerRole
) -> None:
    """Starts a container of the application under the name of `role`, as a
    deployment cut short leaves one."""
    await docker.run_container(
        application_id,
        image_tag(application_id, COMMIT.hash),
        {},
        ResourceLimits(memory_mb=256, cpus=0.5),
        role,
    )


async def advance(
    session_factory: async_sessionmaker[AsyncSession],
    deployment_id: uuid.UUID,
    phase: DeploymentStatus,
) -> None:
    """Moves a pending deployment through the phases up to `phase`, as a pipeline
    stopped in that phase leaves its record."""
    async with session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        for status in PHASES[: PHASES.index(phase) + 1]:
            deployment.status = status
            await session.commit()


async def test_a_deployment_runs_from_pending_to_success(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker, caddy = FakeDockerService(), FakeCaddyService()
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )

    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, caddy
    )
    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    tag = image_tag(committed_application.id, COMMIT.hash)
    container = docker.containers[container_name(committed_application.id)]
    assert deployment.status == DeploymentStatus.SUCCESS
    assert deployment.completed_at is not None
    assert deployment.commit_hash == COMMIT.hash
    assert deployment.commit_subject == COMMIT.subject
    assert deployment.image_tag == tag
    assert deployment.container_id == container.id
    assert docker.images == [tag]
    assert container.image == tag
    assert container.environment == {"GREETING": "hello", "WORKERS": "4"}
    assert container.limits == ResourceLimits(
        memory_mb=committed_application.memory_limit_mb,
        cpus=committed_application.cpu_limit,
    )
    assert caddy.routes == {
        committed_application.id: Route(
            committed_application.id,
            committed_application.domain,
            committed_application.port,
        )
    }
    assert docker.probed_ports == [committed_application.port]
    log = log_path(deployment_id)
    assert deployment.log_uri == str(log)
    assert deployment.log_size == log.stat().st_size
    assert [line.split(" ", 1)[1] for line in log.read_text().splitlines()] == (
        BUILD_OUTPUT
    )
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.RUNNING
    assert application.container_id == container.id
    assert application.image_tag == tag
    assert application.routed_domain == committed_application.domain
    assert application.routed_port == committed_application.port
    # now() is the time its transaction started, the same for both records when
    # one transaction writes them
    assert application.last_deployed_at == deployment.completed_at


async def test_a_changed_domain_and_port_are_routed_by_the_next_deployment(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    caddy = FakeCaddyService(
        Route(committed_application.id, "former.deplocker.com", 8000)
    )
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), FakeDockerService(), caddy
    )

    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )

    assert list(caddy.routes.values()) == [
        Route(
            committed_application.id,
            committed_application.domain,
            committed_application.port,
        )
    ]


async def test_a_domain_and_port_changed_during_a_deployment(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    port = committed_application.port
    gate = Gate(DeploymentStatus.HEALTH_CHECKING)
    caddy = FakeCaddyService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), FakeDockerService(gate), caddy
    )
    execution = asyncio.create_task(
        pipeline.execute(
            await new_deployment(committed_session_factory, committed_application.id)
        )
    )
    async with asyncio.timeout(5):
        await gate.reached.wait()
        async with committed_session_factory() as session:
            application = await session.get_one(
                ApplicationModel, committed_application.id
            )
            application.domain = "moved.deplocker.com"
            application.port = 9000
            await session.commit()
        gate.opened.set()
        await execution

    # The former domain may belong to another application by now, and the new
    # version was checked on the former port
    route = Route(committed_application.id, "moved.deplocker.com", port)
    assert list(caddy.routes.values()) == [route]
    recorded = await read_application(
        committed_session_factory, committed_application.id
    )
    assert (recorded.routed_domain, recorded.routed_port) == (route.domain, port)
    assert recorded.port == 9000


async def test_a_domain_moves_to_the_application_that_deploys_with_it(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    domain = committed_application.domain
    async with committed_session_factory() as session:
        # Went live with the domain, then gave it up without deploying since
        former = ApplicationModel(
            project_id=committed_application.project_id,
            name="Former storefront",
            slug="former-storefront",
            description="The shop's former website.",
            git_url="https://github.com/deployer/former-storefront",
            env_vars={},
            domain="former.deplocker.com",
            routed_domain=domain,
            routed_port=8000,
        )
        session.add(former)
        await session.commit()
    caddy = FakeCaddyService(Route(former.id, domain, 8000))
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), FakeDockerService(), caddy
    )

    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )

    assert list(caddy.routes) == [committed_application.id]
    former = await read_application(committed_session_factory, former.id)
    assert former.routed_domain is None
    assert former.routed_port is None


async def test_a_deployment_without_caddy_fails_and_starts_no_container(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker, caddy = FakeDockerService(), FakeCaddyService()
    caddy.unreachable = True
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, caddy
    )
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )

    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == (
        "Caddy's admin API is unreachable: Connection refused"
    )
    assert docker.history == []


async def test_a_refused_route_gives_the_name_and_the_route_back(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker, caddy = FakeDockerService(), FakeCaddyService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, caddy
    )
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )
    running, routes = dict(docker.containers), dict(caddy.routes)
    async with committed_session_factory() as session:
        application = await session.get_one(ApplicationModel, committed_application.id)
        application.domain = "deplocker.armir.dev"
        await session.commit()
    add_route = caddy.add_route

    async def refuse_the_sites_domain(route: Route) -> None:
        if route.domain == "deplocker.armir.dev":
            raise DomainReservedError(f"{route.domain} is the platform's own domain")
        await add_route(route)

    caddy.add_route = refuse_the_sites_domain  # type: ignore[method-assign]
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )

    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == (
        "deplocker.armir.dev is the platform's own domain"
    )
    assert docker.containers == running
    assert caddy.routes == routes


@pytest.mark.parametrize("phase", PHASES)
async def test_each_phase_is_recorded_as_it_starts(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    phase: DeploymentStatus,
) -> None:
    gate = Gate(phase)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        FakeDockerService(gate),
        FakeCaddyService(),
    )

    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == phase

    gate.opened.set()
    await execution
    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.SUCCESS


async def test_a_client_polling_the_deployment_sees_its_phases_and_build_output(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    # Held in the building phase until the follower shows it
    gate = Gate(DeploymentStatus.BUILDING)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        FakeDockerService(gate),
        FakeCaddyService(),
    )

    execution = asyncio.create_task(pipeline.execute(deployment_id))
    seen: list[DeploymentStatus | LogLine] = []
    async for event in follow_deployment(
        committed_session_factory, deployment_id, execution
    ):
        seen.append(event)
        if event == DeploymentStatus.BUILDING:
            gate.opened.set()

    statuses = [event for event in seen if isinstance(event, DeploymentStatus)]
    order = list(DeploymentStatus)
    assert statuses == sorted(statuses, key=order.index)
    assert statuses[-1] == DeploymentStatus.SUCCESS
    # The build's lines, between the building status and the next one
    building = seen.index(DeploymentStatus.BUILDING)
    lines = seen[building + 1 : building + 1 + len(BUILD_OUTPUT)]
    assert [line.line for line in lines if isinstance(line, LogLine)] == BUILD_OUTPUT


async def test_a_redeploy_hands_the_name_to_the_new_version_once_it_serves(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    first_id = await new_deployment(committed_session_factory, committed_application.id)
    await pipeline.execute(first_id)
    docker.history.clear()

    second_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(second_id)

    name = container_name(committed_application.id)
    next_version = container_name(committed_application.id, ContainerRole.NEXT)
    previous = container_name(committed_application.id, ContainerRole.PREVIOUS)
    assert docker.history == [
        ("run", next_version),
        ("probe", next_version),
        ("rename", name, previous),
        ("rename", next_version, name),
        ("remove", previous),
    ]
    first = await read_deployment(committed_session_factory, first_id)
    second = await read_deployment(committed_session_factory, second_id)
    assert second.status == DeploymentStatus.SUCCESS
    assert list(docker.containers) == [name]
    assert docker.containers[name].id == second.container_id
    assert second.container_id != first.container_id
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.container_id == second.container_id


@pytest.mark.parametrize(("phase", "error"), FAILURES)
async def test_a_failure_in_any_phase_is_recorded_and_leaves_nothing_behind(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    workspaces: Path,
    phase: DeploymentStatus,
    error: str,
) -> None:
    docker = FakeDockerService(fail_at=phase)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(fail_at=phase),
        docker,
        FakeCaddyService(),
    )

    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == error.format(
        image=image_tag(committed_application.id, COMMIT.hash),
        container=container_name(committed_application.id, ContainerRole.NEXT),
        port=committed_application.port,
    )
    assert deployment.completed_at is not None
    # The build's output, up to the failure if it was the build's
    log = log_path(deployment_id)
    built = phase is not DeploymentStatus.CLONING
    assert deployment.log_size == (log.stat().st_size if built else None)
    assert not docker.containers
    assert not any(workspaces.iterdir())
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED
    assert application.container_id is None


@pytest.mark.parametrize("phase", PHASES)
async def test_a_failed_redeploy_leaves_the_running_version_and_its_record(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    phase: DeploymentStatus,
) -> None:
    git = FakeGitService()
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, git, docker, FakeCaddyService()
    )
    first_id = await new_deployment(committed_session_factory, committed_application.id)
    await pipeline.execute(first_id)
    running = dict(docker.containers)

    git.fail_at = docker.fail_at = phase
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )

    assert docker.containers == running
    first = await read_deployment(committed_session_factory, first_id)
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.RUNNING
    assert application.container_id == first.container_id
    assert application.image_tag == first.image_tag
    assert application.last_deployed_at == first.completed_at


async def test_a_failure_during_the_switch_leaves_the_running_version_its_name(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    first_id = await new_deployment(committed_session_factory, committed_application.id)
    await pipeline.execute(first_id)
    running = dict(docker.containers)
    name = container_name(committed_application.id)
    next_version = container_name(committed_application.id, ContainerRole.NEXT)
    rename = docker._rename

    async def fail_to_take_the_name(old_name: str, new_name: str) -> None:
        if (old_name, new_name) == (next_version, name):
            raise DaemonError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "driver failed to rename the container",
            )
        await rename(old_name, new_name)

    monkeypatch.setattr(docker, "_rename", fail_to_take_the_name)
    second_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(second_id)

    second = await read_deployment(committed_session_factory, second_id)
    assert second.status == DeploymentStatus.FAILED
    assert second.error_message == "driver failed to rename the container"
    assert docker.containers == running
    first = await read_deployment(committed_session_factory, first_id)
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.RUNNING
    assert application.container_id == first.container_id
    assert application.image_tag == first.image_tag
    assert application.last_deployed_at == first.completed_at


async def test_a_success_that_cannot_be_recorded_gives_the_name_and_the_route_back(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker, caddy = FakeDockerService(), FakeCaddyService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, caddy
    )
    first_id = await new_deployment(committed_session_factory, committed_application.id)
    await pipeline.execute(first_id)
    running = dict(docker.containers)
    docker.history.clear()
    # The route as it was before the application's domain and port changed
    former = Route(committed_application.id, "former.deplocker.com", 8000)
    caddy.routes[committed_application.id] = former
    second_id = await new_deployment(
        committed_session_factory, committed_application.id
    )

    def refuse_the_success(session: Session, *_: object) -> None:
        if any(
            isinstance(record, DeploymentModel)
            and record.status == DeploymentStatus.SUCCESS
            for record in session.dirty
        ):
            raise RuntimeError("The record cannot be written")

    sqlalchemy_event.listen(Session, "before_flush", refuse_the_success)
    try:
        with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
            await pipeline.execute(second_id)
    finally:
        sqlalchemy_event.remove(Session, "before_flush", refuse_the_success)

    second = await read_deployment(committed_session_factory, second_id)
    assert second.status == DeploymentStatus.FAILED
    assert second.error_message == UNEXPECTED_FAILURE
    assert "The record cannot be written" in caplog.text
    name = container_name(committed_application.id)
    next_version = container_name(committed_application.id, ContainerRole.NEXT)
    previous = container_name(committed_application.id, ContainerRole.PREVIOUS)
    # The switch, then the restore that undoes it
    assert docker.history[2:] == [
        ("rename", name, previous),
        ("rename", next_version, name),
        ("rename", name, next_version),
        ("rename", previous, name),
        ("remove", next_version),
    ]
    assert docker.containers == running
    assert list(caddy.routes.values()) == [former]
    first = await read_deployment(committed_session_factory, first_id)
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.RUNNING
    assert application.container_id == first.container_id


async def test_a_cancel_during_the_switch_finds_the_deployment_finished(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker = FakeDockerService()
    renaming, release = hold_the_switch(docker)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await renaming.wait()

    cancelling = asyncio.create_task(cancel(committed_session_factory, deployment_id))
    await asyncio.sleep(0.2)
    waited = not cancelling.done()
    release.set()
    await execution

    # The cancel waited for the deployment's row, which the switch held locked
    assert waited
    with pytest.raises(DeploymentFinishedError):
        await cancelling

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.SUCCESS
    assert deployment.cancel_requested_at is None
    name = container_name(committed_application.id)
    assert list(docker.containers) == [name]
    assert docker.containers[name].id == deployment.container_id


async def test_an_api_stop_during_the_switch_lets_the_deployment_succeed(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )
    renaming, release = hold_the_switch(docker)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await renaming.wait()

    execution.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.SUCCESS
    # The previous version is removed, and the new one serves under the name
    name = container_name(committed_application.id)
    assert list(docker.containers) == [name]
    assert docker.containers[name].id == deployment.container_id
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.container_id == deployment.container_id


@pytest.mark.parametrize(
    ("stepped_aside", "left"),
    [
        pytest.param(False, ContainerRole.NEXT, id="before-the-switch"),
        pytest.param(True, ContainerRole.NEXT, id="between-the-renames"),
        pytest.param(True, ContainerRole.CURRENT, id="after-the-renames"),
        pytest.param(False, ContainerRole.PREVIOUS, id="after-the-success"),
    ],
)
async def test_the_next_deployment_repairs_a_switch_cut_short(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    stepped_aside: bool,
    left: ContainerRole,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )
    name = container_name(committed_application.id)
    # A deployment cut short left a container under the name of `left`, with
    # the recorded version stepped aside or not
    if stepped_aside:
        await docker._rename(
            name, container_name(committed_application.id, ContainerRole.PREVIOUS)
        )
    await start(docker, committed_application.id, left)

    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.SUCCESS
    assert list(docker.containers) == [name]
    assert docker.containers[name].id == deployment.container_id


async def test_a_refused_restore_fails_the_deployment_and_changes_nothing(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )
    name = container_name(committed_application.id)
    next_version = container_name(committed_application.id, ContainerRole.NEXT)
    # The recorded version stepped aside, and containers the record does not name
    # hold the application's name and the next version's
    await docker._rename(
        name, container_name(committed_application.id, ContainerRole.PREVIOUS)
    )
    await start(docker, committed_application.id, ContainerRole.CURRENT)
    await start(docker, committed_application.id, ContainerRole.NEXT)
    staged = dict(docker.containers)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == (
        f'Conflict. The container name "/{next_version}" is already in use'
    )
    assert "were not restored" in caplog.text
    assert docker.containers == staged


async def test_an_unexpected_error_is_logged_and_recorded_as_such(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail(repository: Path) -> Commit:
        raise RuntimeError("The disk is full")

    git = FakeGitService()
    monkeypatch.setattr(git, "read_head_commit", fail)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory, git, FakeDockerService(), FakeCaddyService()
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == UNEXPECTED_FAILURE
    assert "The disk is full" in caplog.text


@pytest.mark.parametrize("phase", PHASES)
async def test_a_cancelled_deployment_is_recorded_and_leaves_nothing_behind(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    workspaces: Path,
    phase: DeploymentStatus,
) -> None:
    gate = Gate(phase)
    docker = FakeDockerService(gate)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(gate), docker, FakeCaddyService()
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == INTERRUPTED
    assert deployment.completed_at is not None
    assert not docker.containers
    assert not any(workspaces.iterdir())
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED


@pytest.mark.parametrize("phase", PHASES)
async def test_a_deployment_cancelled_in_any_phase_stops_and_leaves_nothing_behind(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    workspaces: Path,
    phase: DeploymentStatus,
) -> None:
    # The gate stays closed: the deployment stops by itself, once it finds its
    # record cancelled
    gate = Gate(phase)
    docker = FakeDockerService(gate)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        docker,
        FakeCaddyService(),
        watch_interval=0.05,
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    await cancel(committed_session_factory, deployment_id)
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert deployment.error_message == CANCELLED
    assert not docker.containers
    assert not any(workspaces.iterdir())
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED
    assert application.container_id is None


async def test_a_cancelled_deployment_holds_its_application_until_it_has_stopped(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    # The watch is too slow to notice the cancel: the deployment stops at its next
    # status, once the gate opens
    gate = Gate(DeploymentStatus.BUILDING)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        FakeDockerService(gate),
        FakeCaddyService(),
        watch_interval=3600,
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    await cancel(committed_session_factory, deployment_id)
    with pytest.raises(DeploymentInProgressError):
        await new_deployment(committed_session_factory, committed_application.id)
    gate.opened.set()
    await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    # Once it has stopped, the application deploys again
    await new_deployment(committed_session_factory, committed_application.id)


async def test_a_cancelled_deployment_holds_its_application_while_it_cleans_up(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    gate = Gate(DeploymentStatus.HEALTH_CHECKING)
    docker = FakeDockerService(gate)
    removing, release = hold_the_cleanup(docker)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        docker,
        FakeCaddyService(),
        watch_interval=0.05,
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    await cancel(committed_session_factory, deployment_id)
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await removing.wait()
    with pytest.raises(DeploymentInProgressError):
        await new_deployment(committed_session_factory, committed_application.id)
    release.set()
    await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert not docker.containers
    await new_deployment(committed_session_factory, committed_application.id)


async def test_a_cleanup_runs_to_its_end_when_the_api_stops_meanwhile(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    gate = Gate(DeploymentStatus.HEALTH_CHECKING)
    docker = FakeDockerService(gate)
    removing, release = hold_the_cleanup(docker)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        docker,
        FakeCaddyService(),
        watch_interval=0.05,
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()
    await cancel(committed_session_factory, deployment_id)
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await removing.wait()

    execution.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert deployment.error_message == CANCELLED
    assert not docker.containers
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED


async def test_a_deployment_finished_elsewhere_removes_its_new_version(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    gate = Gate(DeploymentStatus.HEALTH_CHECKING)
    docker = FakeDockerService(gate)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        docker,
        FakeCaddyService(),
        watch_interval=0.05,
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    # As the startup cleanup of an API in another process does
    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        deployment.status = DeploymentStatus.FAILED
        await session.commit()
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message is None
    assert not docker.containers
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED
    assert application.container_id is None


async def test_a_deployment_cancelled_before_it_starts_does_nothing(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker = FakeDockerService()
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await cancel(committed_session_factory, deployment_id)
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert deployment.error_message == CANCELLED
    assert deployment.commit_hash is None
    assert not docker.images
    assert not caplog.records


async def test_a_container_left_behind_is_logged_and_removed_by_the_next_deployment(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker = FakeDockerService(fail_at=DeploymentStatus.HEALTH_CHECKING)
    remove = docker._remove

    async def fail_to_remove(name: str) -> bool:
        if name in docker.containers:
            raise DaemonError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "driver failed to remove the container",
            )
        return await remove(name)

    monkeypatch.setattr(docker, "_remove", fail_to_remove)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert "exited with code 1" in (deployment.error_message or "")
    assert "were not restored" in caplog.text
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED
    assert application.container_id is None
    next_version = container_name(committed_application.id, ContainerRole.NEXT)
    assert list(docker.containers) == [next_version]

    # The daemon removes containers again, and the next deployment's restore
    # removes the one left behind
    monkeypatch.undo()
    docker.fail_at = None
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.SUCCESS
    name = container_name(committed_application.id)
    assert list(docker.containers) == [name]
    assert docker.containers[name].id == deployment.container_id


async def test_a_deployment_finished_elsewhere_keeps_its_record(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = Gate(DeploymentStatus.BUILDING)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        FakeDockerService(gate),
        FakeCaddyService(),
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        deployment.status = DeploymentStatus.CANCELLED
        await session.commit()
    gate.opened.set()
    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert deployment.error_message is None
    assert not caplog.records


async def test_a_deployment_cancelled_before_its_success_is_recorded_is_undone(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    # The deployment is cancelled while its health check runs, and its watch is
    # too slow to notice, so the check before the switch is the one that stops it
    gate = Gate(DeploymentStatus.HEALTH_CHECKING)
    docker = FakeDockerService(gate)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        docker,
        FakeCaddyService(),
        watch_interval=3600,
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    await cancel(committed_session_factory, deployment_id)
    gate.opened.set()
    await execution

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert not docker.containers
    assert not [step for step in docker.history if step[0] == "rename"]
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.CREATED
    assert application.container_id is None
    assert application.image_tag is None
    assert application.last_deployed_at is None


async def test_a_deployment_deleted_meanwhile_stays_deleted(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = Gate(DeploymentStatus.BUILDING)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(gate),
        FakeDockerService(gate),
        FakeCaddyService(),
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    async with committed_session_factory() as session:
        await session.delete(await session.get_one(DeploymentModel, deployment_id))
        await session.commit()
    gate.opened.set()
    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await execution

    async with committed_session_factory() as session:
        assert await session.get(DeploymentModel, deployment_id) is None
    assert not caplog.records


async def test_a_failure_that_cannot_be_recorded_is_logged(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def unrecordable(
        deployment: DeploymentModel, status: DeploymentStatus, reason: str
    ) -> None:
        raise RuntimeError("The record cannot be written")

    monkeypatch.setattr(
        DeploymentPipeline, "_mark_finished", staticmethod(unrecordable)
    )
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    phase = DeploymentStatus.BUILDING
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(fail_at=phase),
        FakeDockerService(fail_at=phase),
        FakeCaddyService(),
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.BUILDING
    assert f"Deployment {deployment_id}: its end was not recorded" in caplog.text
    assert "The record cannot be written" in caplog.text


@pytest.mark.parametrize("phase", [DeploymentStatus.PENDING, *PHASES])
async def test_deployments_left_unfinished_are_recorded_as_interrupted(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    phase: DeploymentStatus,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    finished_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(finished_id)
    running = dict(docker.containers)
    unfinished_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    if phase is not DeploymentStatus.PENDING:
        await advance(committed_session_factory, unfinished_id, phase)
    if phase in (DeploymentStatus.DEPLOYING, DeploymentStatus.HEALTH_CHECKING):
        # The new version the unfinished deployment started
        await start(docker, committed_application.id, ContainerRole.NEXT)

    assert await pipeline.finish_interrupted_deployments() == 1

    unfinished = await read_deployment(committed_session_factory, unfinished_id)
    assert unfinished.status == DeploymentStatus.FAILED
    assert unfinished.error_message == INTERRUPTED
    assert unfinished.completed_at is not None
    finished = await read_deployment(committed_session_factory, finished_id)
    assert finished.status == DeploymentStatus.SUCCESS
    assert finished.error_message is None
    assert docker.containers == running
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.RUNNING
    assert application.container_id == finished.container_id
    assert application.image_tag == finished.image_tag


@pytest.mark.parametrize(
    "left",
    [
        pytest.param(ContainerRole.NEXT, id="between-the-renames"),
        pytest.param(ContainerRole.CURRENT, id="after-the-renames"),
    ],
)
async def test_the_startup_cleanup_gives_the_name_back_after_a_switch_cut_short(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    left: ContainerRole,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(), docker, FakeCaddyService()
    )
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )
    running = dict(docker.containers)
    unfinished_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await advance(
        committed_session_factory, unfinished_id, DeploymentStatus.HEALTH_CHECKING
    )
    # The running version stepped aside, and the new one, under the name `left`,
    # had yet to take the name or to have its success recorded
    await docker._rename(
        container_name(committed_application.id),
        container_name(committed_application.id, ContainerRole.PREVIOUS),
    )
    await start(docker, committed_application.id, left)

    assert await pipeline.finish_interrupted_deployments() == 1

    unfinished = await read_deployment(committed_session_factory, unfinished_id)
    assert unfinished.status == DeploymentStatus.FAILED
    assert unfinished.error_message == INTERRUPTED
    assert docker.containers == running


async def test_a_deployment_left_unfinished_after_its_cancel_is_recorded_cancelled(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await advance(committed_session_factory, deployment_id, DeploymentStatus.BUILDING)
    await cancel(committed_session_factory, deployment_id)
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(),
        FakeDockerService(),
        FakeCaddyService(),
    )

    assert await pipeline.finish_interrupted_deployments() == 1

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.CANCELLED
    assert deployment.error_message == CANCELLED


async def test_an_error_with_one_unfinished_deployment_leaves_the_others_failed(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0
    mark_finished = DeploymentPipeline._mark_finished

    def unrecordable_once(
        deployment: DeploymentModel, status: DeploymentStatus, reason: str
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("The record cannot be written")
        mark_finished(deployment, status, reason)

    monkeypatch.setattr(
        DeploymentPipeline, "_mark_finished", staticmethod(unrecordable_once)
    )
    # Each application has one deployment in progress at most
    async with committed_session_factory() as session:
        other = ApplicationModel(
            project_id=committed_application.project_id,
            name="Back office",
            slug="back-office",
            description="The shop's back office.",
            git_url="https://github.com/deployer/back-office",
            env_vars={},
            domain="back-office.deplocker.com",
        )
        session.add(other)
        await session.commit()
    ids = [
        await new_deployment(committed_session_factory, application_id)
        for application_id in (committed_application.id, other.id)
    ]
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(),
        FakeDockerService(),
        FakeCaddyService(),
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        assert await pipeline.finish_interrupted_deployments() == 1

    statuses = [
        (await read_deployment(committed_session_factory, i)).status for i in ids
    ]
    assert sorted(statuses) == sorted(
        [DeploymentStatus.PENDING, DeploymentStatus.FAILED]
    )
    assert "its end was not recorded" in caplog.text
