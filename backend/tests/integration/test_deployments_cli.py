import asyncio
import uuid

import anyio
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner, Result

from app.cli import app
from app.models import ApplicationModel, DeploymentModel
from app.schemas.applications import AppStatus
from app.schemas.deployments import DeploymentStatus
from app.services.docker import ResourceLimits
from app.utils.deployments.logs import DeploymentLogWriter, log_path
from app.utils.docker.names import ContainerRole, container_name, image_tag
from tests.deployment_fakes import (
    BUILD_OUTPUT,
    COMMIT,
    FakeCaddyService,
    FakeDockerService,
    FakeGitService,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("command_database")]


def use_fakes(
    monkeypatch: pytest.MonkeyPatch, git: FakeGitService, docker: FakeDockerService
) -> None:
    """Has the commands use `git` and `docker` in place of the real services, and
    a stand-in for Caddy."""
    monkeypatch.setattr("app.cli.deployments.GitService", lambda: git)
    monkeypatch.setattr("app.cli.deployments.DockerService", lambda client: docker)
    monkeypatch.setattr(
        "app.cli.deployments.CaddyService", lambda client: FakeCaddyService()
    )


async def invoke(*arguments: str) -> Result:
    """Runs a deplocker command in a thread: the command starts an event loop,
    which cannot run inside the test's."""
    return await anyio.to_thread.run_sync(lambda: CliRunner().invoke(app, arguments))


async def test_run_and_show(
    monkeypatch: pytest.MonkeyPatch, committed_application: ApplicationModel
) -> None:
    docker = FakeDockerService()
    use_fakes(monkeypatch, FakeGitService(), docker)

    result = await invoke("deployments", "run", str(committed_application.id))

    assert result.exit_code == 0
    progress, summary = result.stdout.split("\n\n")
    assert progress.splitlines()[-1] == "success"
    # The build's output, indented. The building status itself may pass between
    # two readings of the record
    assert [line for line in progress.splitlines() if line.startswith("  ")] == [
        f"  {line}" for line in BUILD_OUTPUT
    ]
    container = docker.containers[container_name(committed_application.id)]
    deployment, *fields, took = summary.splitlines()
    assert fields == [
        "Status      success",
        f"Commit      {COMMIT.hash}",
        f"Image       {image_tag(committed_application.id, COMMIT.hash)}",
        f"Container   {container.id}",
        "Application running",
        f"Domain      {committed_application.domain}",
    ]
    assert took.startswith("Took")

    result = await invoke("deployments", "show", deployment.split()[1])

    assert result.exit_code == 0
    assert f"Application {committed_application.id}" in result.stdout
    assert "Status      success" in result.stdout
    assert f"Subject     {COMMIT.subject}" in result.stdout


async def test_logs(
    monkeypatch: pytest.MonkeyPatch, committed_application: ApplicationModel
) -> None:
    use_fakes(monkeypatch, FakeGitService(), FakeDockerService())
    result = await invoke("deployments", "run", str(committed_application.id))
    deployment_id = result.stdout.split("Deployment")[1].split()[0]

    result = await invoke("deployments", "logs", deployment_id)

    assert result.exit_code == 0
    lines, next_offset = result.stdout.split("\n\n")
    assert [line.split("  ", 1)[1] for line in lines.splitlines()] == BUILD_OUTPUT
    offset = next_offset.split()[-1]

    result = await invoke("deployments", "logs", deployment_id, "--offset", offset)

    assert result.exit_code == 0
    assert result.stdout == f"\nNext offset {offset}\n"

    result = await invoke("deployments", "logs", deployment_id, "--offset", "5")

    assert result.exit_code == 1
    assert "Offset 5 is not at the start of a line" in result.stderr


# In each error, {image} stands for the tag of the image the deployment builds
@pytest.mark.parametrize(
    ("phase", "error"),
    [
        (DeploymentStatus.CLONING, "Branch 'main' not found in the repository"),
        (DeploymentStatus.BUILDING, "Build failed with exit status 1"),
        (DeploymentStatus.DEPLOYING, "Image {image} does not exist"),
        (DeploymentStatus.HEALTH_CHECKING, "exited with code 1"),
    ],
)
async def test_run_of_a_deployment_that_fails(
    monkeypatch: pytest.MonkeyPatch,
    committed_application: ApplicationModel,
    phase: DeploymentStatus,
    error: str,
) -> None:
    use_fakes(
        monkeypatch, FakeGitService(fail_at=phase), FakeDockerService(fail_at=phase)
    )

    result = await invoke("deployments", "run", str(committed_application.id))

    assert result.exit_code == 1
    image = image_tag(committed_application.id, COMMIT.hash)
    assert error.format(image=image) in result.stderr
    assert f"Status      {DeploymentStatus.FAILED}" in result.stdout
    # A failed deployment leaves the application as it was
    assert f"Application {AppStatus.CREATED.value}" in result.stdout


async def test_run_during_a_deployment_of_the_application(
    committed_application: ApplicationModel,
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with committed_session_factory() as session:
        session.add(DeploymentModel(application_id=committed_application.id))
        await session.commit()

    result = await invoke("deployments", "run", str(committed_application.id))

    assert result.exit_code == 1
    assert (
        f"Application {committed_application.id} has a deployment in progress"
        in result.stderr
    )


async def test_run_of_an_application_that_does_not_exist() -> None:
    application_id = uuid.uuid4()

    result = await invoke("deployments", "run", str(application_id))

    assert result.exit_code == 1
    assert f"No application {application_id}" in result.stderr


async def test_show_of_a_deployment_that_does_not_exist() -> None:
    deployment_id = uuid.uuid4()

    result = await invoke("deployments", "show", str(deployment_id))

    assert result.exit_code == 1
    assert f"No deployment {deployment_id}" in result.stderr


async def committed_deployment(
    session_factory: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    status: DeploymentStatus = DeploymentStatus.PENDING,
) -> uuid.UUID:
    """Commits a deployment of an application, pending or failed, and returns
    its id."""
    async with session_factory() as session:
        deployment = DeploymentModel(application_id=application_id)
        session.add(deployment)
        await session.commit()
        if status != DeploymentStatus.PENDING:
            deployment.status = status
            await session.commit()
        return deployment.id


async def test_logs_followed_until_the_deployment_has_finished(
    monkeypatch: pytest.MonkeyPatch,
    committed_application: ApplicationModel,
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    monkeypatch.setattr("app.utils.deployments.progress.FOLLOW_INTERVAL_SECONDS", 0.02)
    deployment_id = await committed_deployment(
        committed_session_factory, committed_application.id
    )
    path = log_path(deployment_id)
    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        deployment.log_uri = str(path)
        await session.commit()

        with DeploymentLogWriter(path) as log:
            await log.append(BUILD_OUTPUT[0])
            following = asyncio.create_task(
                invoke("deployments", "logs", str(deployment_id), "--follow")
            )
            # Several reads pass without a new line
            await asyncio.sleep(0.3)
            assert not following.done()
            await log.append(BUILD_OUTPUT[1])
        deployment.status = DeploymentStatus.FAILED
        await session.commit()

    async with asyncio.timeout(5):
        result = await following
    assert result.exit_code == 0
    lines, next_offset = result.stdout.split("\n\n")
    assert [line.split("  ", 1)[1] for line in lines.splitlines()] == BUILD_OUTPUT
    assert next_offset == f"Next offset {log.size}\n"


async def test_cancel(
    committed_application: ApplicationModel,
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    deployment_id = await committed_deployment(
        committed_session_factory, committed_application.id
    )

    result = await invoke("deployments", "cancel", str(deployment_id))

    assert result.exit_code == 0
    assert f"Status      {DeploymentStatus.PENDING}" in result.stdout
    assert "Cancel      requested" in result.stdout
    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
    assert deployment.cancel_requested_at is not None


async def test_cancel_of_a_finished_deployment(
    committed_application: ApplicationModel,
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    deployment_id = await committed_deployment(
        committed_session_factory, committed_application.id, DeploymentStatus.FAILED
    )

    result = await invoke("deployments", "cancel", str(deployment_id))

    assert result.exit_code == 1
    assert f"Deployment {deployment_id} has already finished" in result.stderr


async def test_cancel_of_a_deployment_that_does_not_exist() -> None:
    deployment_id = uuid.uuid4()

    result = await invoke("deployments", "cancel", str(deployment_id))

    assert result.exit_code == 1
    assert f"No deployment {deployment_id}" in result.stderr


async def test_restore(
    monkeypatch: pytest.MonkeyPatch, committed_application: ApplicationModel
) -> None:
    docker = FakeDockerService()
    use_fakes(monkeypatch, FakeGitService(), docker)
    limits = ResourceLimits(memory_mb=64, cpus=0.5)
    # Left between the two renames of a switch
    previous = await docker.run_container(
        committed_application.id, "busybox:1.36", {}, limits, ContainerRole.PREVIOUS
    )
    await docker.run_container(
        committed_application.id, "busybox:1.36", {}, limits, ContainerRole.NEXT
    )

    result = await invoke("deployments", "restore", str(committed_application.id))

    assert result.exit_code == 0
    name = container_name(committed_application.id)
    assert result.stdout == f"Container   {name}\nID          {previous.id}\n"
    assert list(docker.containers) == [name]
    assert docker.containers[name].id == previous.id


async def test_restore_during_a_deployment_of_the_application(
    monkeypatch: pytest.MonkeyPatch,
    committed_application: ApplicationModel,
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    docker = FakeDockerService()
    use_fakes(monkeypatch, FakeGitService(), docker)
    limits = ResourceLimits(memory_mb=64, cpus=0.5)
    for role in (ContainerRole.PREVIOUS, ContainerRole.NEXT):
        await docker.run_container(
            committed_application.id, "busybox:1.36", {}, limits, role
        )
    staged = dict(docker.containers)
    await committed_deployment(committed_session_factory, committed_application.id)

    result = await invoke("deployments", "restore", str(committed_application.id))

    assert result.exit_code == 1
    assert (
        f"Application {committed_application.id} has a deployment in progress"
        in result.stderr
    )
    assert docker.containers == staged


async def test_restore_of_an_application_that_does_not_exist() -> None:
    application_id = uuid.uuid4()

    result = await invoke("deployments", "restore", str(application_id))

    assert result.exit_code == 1
    assert f"No application {application_id}" in result.stderr
