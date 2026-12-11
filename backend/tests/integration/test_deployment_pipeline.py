import asyncio
import logging
import tempfile
import uuid
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ApplicationModel, DeploymentModel
from app.schemas.applications import AppStatus
from app.schemas.deployments import DeploymentStatus, LogLine
from app.services.deployment import DeploymentService
from app.services.deployment_pipeline import (
    INTERRUPTED,
    UNEXPECTED_FAILURE,
    DeploymentPipeline,
)
from app.services.docker import DaemonError, ResourceLimits
from app.services.git import Commit
from app.utils.deployments.logs import log_path
from app.utils.deployments.progress import follow_deployment
from app.utils.docker.names import container_name, image_tag
from tests.deployment_fakes import (
    BUILD_OUTPUT,
    COMMIT,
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
# the tag of the image the deployment builds, {container} for its container's
# name and {port} for the application's port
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
    docker = FakeDockerService()
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )

    pipeline = DeploymentPipeline(committed_session_factory, FakeGitService(), docker)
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
    # now() is the time its transaction started, the same for both records when
    # one transaction writes them
    assert application.last_deployed_at == deployment.completed_at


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
        committed_session_factory, FakeGitService(gate), FakeDockerService(gate)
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
        committed_session_factory, FakeGitService(gate), FakeDockerService(gate)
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


async def test_a_redeploy_replaces_the_container(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(committed_session_factory, FakeGitService(), docker)
    first_id = await new_deployment(committed_session_factory, committed_application.id)
    await pipeline.execute(first_id)

    second_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(second_id)

    first = await read_deployment(committed_session_factory, first_id)
    second = await read_deployment(committed_session_factory, second_id)
    assert second.status == DeploymentStatus.SUCCESS
    assert list(docker.containers) == [container_name(committed_application.id)]
    assert docker.containers[container_name(committed_application.id)].id == (
        second.container_id
    )
    assert second.container_id != first.container_id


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
        committed_session_factory, FakeGitService(fail_at=phase), docker
    )

    await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert deployment.error_message == error.format(
        image=image_tag(committed_application.id, COMMIT.hash),
        container=container_name(committed_application.id),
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
    replaced = phase in (DeploymentStatus.DEPLOYING, DeploymentStatus.HEALTH_CHECKING)
    assert application.status == (AppStatus.FAILED if replaced else AppStatus.CREATED)
    assert application.container_id is None


@pytest.mark.parametrize(
    ("phase", "kept"),
    [
        (DeploymentStatus.CLONING, True),
        (DeploymentStatus.BUILDING, True),
        (DeploymentStatus.DEPLOYING, False),
        (DeploymentStatus.HEALTH_CHECKING, False),
    ],
)
async def test_a_failed_redeploy_keeps_the_running_container_until_it_replaces_it(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    phase: DeploymentStatus,
    kept: bool,
) -> None:
    git = FakeGitService()
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(committed_session_factory, git, docker)
    first_id = await new_deployment(committed_session_factory, committed_application.id)
    await pipeline.execute(first_id)
    running = dict(docker.containers)

    git.fail_at = docker.fail_at = phase
    await pipeline.execute(
        await new_deployment(committed_session_factory, committed_application.id)
    )

    assert docker.containers == (running if kept else {})
    first = await read_deployment(committed_session_factory, first_id)
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert (application.status, application.container_id, application.image_tag) == (
        (AppStatus.RUNNING, first.container_id, first.image_tag)
        if kept
        else (AppStatus.FAILED, None, None)
    )
    assert application.last_deployed_at == first.completed_at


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
    pipeline = DeploymentPipeline(committed_session_factory, git, FakeDockerService())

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
        committed_session_factory, FakeGitService(gate), docker
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    execution.cancel()
    # The cleanup removes the container again, through the gate of the deploying
    # phase
    gate.opened.set()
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
    replacing = phase in (DeploymentStatus.DEPLOYING, DeploymentStatus.HEALTH_CHECKING)
    assert application.status == (AppStatus.FAILED if replacing else AppStatus.CREATED)


async def test_a_container_left_behind_still_lets_the_failure_be_recorded(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    caplog: pytest.LogCaptureFixture,
) -> None:
    docker = FakeDockerService(fail_at=DeploymentStatus.HEALTH_CHECKING)
    removals = 0
    remove = docker.remove_container

    async def remove_while_the_daemon_answers(application_id: uuid.UUID) -> bool:
        nonlocal removals
        removals += 1
        # The removal of the failed deployment's container
        if removals == 2:
            raise DaemonError(500, "driver failed to remove the container")
        return await remove(application_id)

    docker.remove_container = remove_while_the_daemon_answers  # type: ignore[method-assign]
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(committed_session_factory, FakeGitService(), docker)

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.FAILED
    assert "exited with code 1" in (deployment.error_message or "")
    assert "was not removed" in caplog.text
    # The application names the container that remains
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert application.status == AppStatus.FAILED
    assert application.container_id == deployment.container_id
    assert application.image_tag == deployment.image_tag
    assert deployment.container_id in {c.id for c in docker.containers.values()}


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
        committed_session_factory, FakeGitService(gate), FakeDockerService(gate)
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


async def test_the_application_changes_only_with_its_deployments_record(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    # Another writer finishes the deployment while its health check runs, so the
    # pipeline's final write, which records the success, is refused
    gate = Gate(DeploymentStatus.HEALTH_CHECKING)
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    pipeline = DeploymentPipeline(
        committed_session_factory, FakeGitService(gate), FakeDockerService(gate)
    )
    execution = asyncio.create_task(pipeline.execute(deployment_id))
    async with asyncio.timeout(REACH_TIMEOUT_SECONDS):
        await gate.reached.wait()

    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        deployment.status = DeploymentStatus.CANCELLED
        await session.commit()
    gate.opened.set()
    await execution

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
        committed_session_factory, FakeGitService(gate), FakeDockerService(gate)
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
    def unrecordable(deployment: DeploymentModel, reason: str) -> None:
        raise RuntimeError("The record cannot be written")

    monkeypatch.setattr(DeploymentPipeline, "_mark_failed", staticmethod(unrecordable))
    deployment_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    phase = DeploymentStatus.BUILDING
    pipeline = DeploymentPipeline(
        committed_session_factory,
        FakeGitService(fail_at=phase),
        FakeDockerService(fail_at=phase),
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        await pipeline.execute(deployment_id)

    deployment = await read_deployment(committed_session_factory, deployment_id)
    assert deployment.status == DeploymentStatus.BUILDING
    assert f"Deployment {deployment_id}: its failure was not recorded" in caplog.text
    assert "The record cannot be written" in caplog.text


@pytest.mark.parametrize(
    ("phase", "kept"),
    [
        (DeploymentStatus.PENDING, True),
        (DeploymentStatus.CLONING, True),
        (DeploymentStatus.BUILDING, True),
        (DeploymentStatus.DEPLOYING, False),
        (DeploymentStatus.HEALTH_CHECKING, False),
    ],
)
async def test_deployments_left_unfinished_are_recorded_as_interrupted(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    phase: DeploymentStatus,
    kept: bool,
) -> None:
    docker = FakeDockerService()
    pipeline = DeploymentPipeline(committed_session_factory, FakeGitService(), docker)
    finished_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    await pipeline.execute(finished_id)
    # The application's container, which goes only with a deployment that reached
    # the deploying phase
    running = dict(docker.containers)
    unfinished_id = await new_deployment(
        committed_session_factory, committed_application.id
    )
    if phase is not DeploymentStatus.PENDING:
        await advance(committed_session_factory, unfinished_id, phase)

    assert await pipeline.fail_interrupted_deployments() == 1

    unfinished = await read_deployment(committed_session_factory, unfinished_id)
    assert unfinished.status == DeploymentStatus.FAILED
    assert unfinished.error_message == INTERRUPTED
    assert unfinished.completed_at is not None
    finished = await read_deployment(committed_session_factory, finished_id)
    assert finished.status == DeploymentStatus.SUCCESS
    assert finished.error_message is None
    assert docker.containers == (running if kept else {})
    application = await read_application(
        committed_session_factory, committed_application.id
    )
    assert (application.status, application.container_id, application.image_tag) == (
        (AppStatus.RUNNING, finished.container_id, finished.image_tag)
        if kept
        else (AppStatus.FAILED, None, None)
    )


async def test_an_error_with_one_unfinished_deployment_leaves_the_others_failed(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0
    mark_failed = DeploymentPipeline._mark_failed

    def unrecordable_once(deployment: DeploymentModel, reason: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("The record cannot be written")
        mark_failed(deployment, reason)

    monkeypatch.setattr(
        DeploymentPipeline, "_mark_failed", staticmethod(unrecordable_once)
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
        committed_session_factory, FakeGitService(), FakeDockerService()
    )

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_pipeline"):
        assert await pipeline.fail_interrupted_deployments() == 1

    statuses = [
        (await read_deployment(committed_session_factory, i)).status for i in ids
    ]
    assert sorted(statuses) == sorted(
        [DeploymentStatus.PENDING, DeploymentStatus.FAILED]
    )
    assert "its failure was not recorded" in caplog.text
