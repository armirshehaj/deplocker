import asyncio
import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ApplicationModel, DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.deployment import DeploymentService
from app.services.deployment_pipeline import DeploymentPipeline
from app.services.docker import ResourceLimits
from app.utils.deployments.progress import follow_status
from app.utils.docker.names import container_name, image_tag
from tests.deployment_fakes import COMMIT, FakeDockerService, FakeGitService, Gate

pytestmark = pytest.mark.anyio

# How long a test waits for the pipeline to reach a phase
REACH_TIMEOUT_SECONDS = 5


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


@pytest.mark.parametrize(
    "phase",
    [
        DeploymentStatus.CLONING,
        DeploymentStatus.BUILDING,
        DeploymentStatus.DEPLOYING,
        DeploymentStatus.HEALTH_CHECKING,
    ],
)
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


async def test_a_client_polling_the_record_sees_the_phases_in_order(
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
    seen = []
    async for status in follow_status(
        committed_session_factory, deployment_id, execution
    ):
        seen.append(status)
        if status == DeploymentStatus.BUILDING:
            gate.opened.set()

    order = list(DeploymentStatus)
    assert seen == sorted(seen, key=order.index)
    assert DeploymentStatus.BUILDING in seen
    assert seen[-1] == DeploymentStatus.SUCCESS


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
