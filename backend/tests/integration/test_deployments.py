import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.main import app
from app.models import ApplicationModel, DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.deployment_pipeline import DeploymentPipeline
from app.services.deployment_runner import DeploymentRunner
from app.utils.deployments.runner import get_deployment_runner
from app.utils.deployments.transitions import InvalidTransitionError
from app.utils.docker.names import image_tag


@pytest.fixture()
async def committed_deployment_id(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> uuid.UUID:
    """A pending deployment of `committed_application`, committed so that
    separate sessions can each read it."""
    async with committed_session_factory() as session:
        deployment = DeploymentModel(application_id=committed_application.id)
        session.add(deployment)
        await session.commit()

        return deployment.id


async def recorded_status(
    session_factory: async_sessionmaker[AsyncSession], deployment_id: uuid.UUID
) -> DeploymentStatus:
    """The status the database holds for a deployment, read in a new session."""
    async with session_factory() as session:
        deployment = await session.get(DeploymentModel, deployment_id)
        assert deployment is not None
        return deployment.status


@pytest.mark.anyio
async def test_a_deploy_request_starts_a_pending_deployment(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    deployment_runner: MagicMock,
) -> None:
    application_id = application_create_test.json()["id"]

    response = await authenticated_client.post(f"/applications/{application_id}/deploy")

    assert response.status_code == 202
    deployment = response.json()
    assert deployment["application_id"] == application_id
    assert deployment["status"] == "pending"
    deployment_runner.start.assert_called_once_with(uuid.UUID(deployment["id"]))


@pytest.mark.anyio
async def test_a_deploy_request_is_answered_while_the_deployment_runs(
    authenticated_client: AsyncClient, application_create_test: Response
) -> None:
    started, finish = asyncio.Event(), asyncio.Event()

    async def run_until_told(deployment_id: uuid.UUID) -> None:
        started.set()
        await finish.wait()

    pipeline = AsyncMock(spec=DeploymentPipeline)
    pipeline.execute.side_effect = run_until_told
    runner = DeploymentRunner(pipeline)
    app.dependency_overrides[get_deployment_runner] = lambda: runner

    async with asyncio.timeout(5):
        response = await authenticated_client.post(
            f"/applications/{application_create_test.json()['id']}/deploy"
        )
        await started.wait()

        assert response.status_code == 202
        (deployment,) = runner.tasks
        assert not deployment.done()

        finish.set()
        await deployment


@pytest.mark.anyio
async def test_deployment_records_its_commit_image_container_and_failure_reason(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
) -> None:
    application_id = uuid.UUID(application_create_test.json()["id"])
    commit_hash = "9c1e4b7a2f8d3e6c5b0a9f8e7d6c5b4a3f2e1d0c"
    recorded = {
        "commit_hash": commit_hash,
        "commit_subject": "Serve the API over HTTPS",
        "image_tag": image_tag(application_id, commit_hash),
        "container_id": "6f1d0c2b9a8e7d3c" * 4,
        "error_message": "The deployment failed unexpectedly.",
    }

    create_response = await authenticated_client.post(
        f"/applications/{application_id}/deploy"
    )
    assert create_response.status_code == 202
    created = create_response.json()
    assert {field: created[field] for field in recorded} == dict.fromkeys(recorded)

    deployment_id = created["id"]
    deployment = await test_db_session.get(DeploymentModel, uuid.UUID(deployment_id))
    assert deployment is not None
    for field, value in recorded.items():
        setattr(deployment, field, value)
    await test_db_session.commit()
    test_db_session.expire_all()

    response = await authenticated_client.get(f"/deployments/{deployment_id}")
    assert response.status_code == 200
    shown = response.json()
    assert {field: shown[field] for field in recorded} == recorded


@pytest.mark.anyio
async def test_a_status_write_based_on_a_stale_read_raises(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
) -> None:
    async with (
        committed_session_factory() as first,
        committed_session_factory() as second,
    ):
        # Both read the deployment while it is pending
        first_read = await first.get(DeploymentModel, committed_deployment_id)
        second_read = await second.get(DeploymentModel, committed_deployment_id)
        assert first_read is not None
        assert second_read is not None

        first_read.status = DeploymentStatus.CLONING
        await first.commit()

        # Allowed from pending, but the deployment is no longer pending
        second_read.status = DeploymentStatus.CANCELLED
        with pytest.raises(StaleDataError):
            await second.commit()

    recorded = await recorded_status(committed_session_factory, committed_deployment_id)
    assert recorded == DeploymentStatus.CLONING


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path",
    [
        (
            DeploymentStatus.CLONING,
            DeploymentStatus.BUILDING,
            DeploymentStatus.DEPLOYING,
            DeploymentStatus.HEALTH_CHECKING,
            DeploymentStatus.SUCCESS,
        ),
        (DeploymentStatus.CLONING, DeploymentStatus.FAILED),
        (DeploymentStatus.CANCELLED,),
    ],
    ids=["success", "failed", "cancelled"],
)
async def test_a_finished_deployment_keeps_its_status(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
    path: tuple[DeploymentStatus, ...],
) -> None:
    async with committed_session_factory() as session:
        deployment = await session.get(DeploymentModel, committed_deployment_id)
        assert deployment is not None
        for status in path:
            deployment.status = status
            await session.commit()

    final_status = path[-1]
    async with committed_session_factory() as session:
        deployment = await session.get(DeploymentModel, committed_deployment_id)
        assert deployment is not None
        for status in DeploymentStatus:
            with pytest.raises(
                InvalidTransitionError,
                match=f"A deployment cannot move from {final_status} to {status}",
            ):
                deployment.status = status
        assert deployment.status == final_status

    recorded = await recorded_status(committed_session_factory, committed_deployment_id)
    assert recorded == final_status
