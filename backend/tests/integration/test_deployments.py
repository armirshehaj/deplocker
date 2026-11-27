import uuid

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.models import (
    ApplicationModel,
    DeploymentModel,
    OrganizationModel,
    ProjectModel,
    UserModel,
)
from app.schemas.deployments import DeploymentStatus
from app.services.deployment import DeploymentService
from app.services.git import Commit
from app.utils.deployments.transitions import InvalidTransitionError
from app.utils.docker.names import image_tag


@pytest.fixture()
async def committed_deployment_id(
    committed_sessions: async_sessionmaker[AsyncSession],
) -> uuid.UUID:
    """A pending deployment, committed with the user, organization, project and
    application it belongs to, so that separate sessions can each read it."""
    async with committed_sessions() as session:
        owner = UserModel(
            username="deployer",
            email="deployer@deplocker.com",
            full_name="Deployer",
            password="not-a-real-hash",
        )
        session.add(owner)
        await session.flush()

        organization = OrganizationModel(
            owner_id=owner.id, name="Deployers", slug="deployers"
        )
        project = ProjectModel(
            organization=organization,
            name="Shop",
            slug="shop",
            description="An online shop.",
        )
        application = ApplicationModel(
            project=project,
            name="Storefront",
            slug="storefront",
            description="The shop's website.",
            git_url="https://github.com/deployer/storefront",
            env_vars={},
            domain="storefront.deplocker.com",
        )
        deployment = DeploymentModel(application=application)
        session.add(deployment)
        await session.commit()

        return deployment.id


async def recorded_status(
    sessions: async_sessionmaker[AsyncSession], deployment_id: uuid.UUID
) -> DeploymentStatus:
    """The status the database holds for a deployment, read in a new session."""
    async with sessions() as session:
        deployment = await session.get(DeploymentModel, deployment_id)
        assert deployment is not None
        return deployment.status


@pytest.mark.anyio
async def test_deployment_records_its_commit(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
) -> None:
    create_response = await authenticated_client.post(
        "/deployments", json={"application_id": application_create_test.json()["id"]}
    )
    assert create_response.status_code == 201
    assert create_response.json()["commit_hash"] is None
    assert create_response.json()["commit_subject"] is None

    deployment_id = create_response.json()["id"]
    deployment = await test_db_session.get(DeploymentModel, uuid.UUID(deployment_id))
    assert deployment is not None

    commit = Commit(
        hash="9c1e4b7a2f8d3e6c5b0a9f8e7d6c5b4a3f2e1d0c",
        subject="Serve the API over HTTPS",
    )
    await DeploymentService(test_db_session).record_commit(deployment, commit)
    test_db_session.expire_all()

    response = await authenticated_client.get(f"/deployments/{deployment_id}")
    assert response.status_code == 200
    assert response.json()["commit_hash"] == commit.hash
    assert response.json()["commit_subject"] == commit.subject


@pytest.mark.anyio
async def test_deployment_records_its_image_container_and_failure_reason(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
) -> None:
    application_id = uuid.UUID(application_create_test.json()["id"])
    create_response = await authenticated_client.post(
        "/deployments", json={"application_id": str(application_id)}
    )
    assert create_response.status_code == 201
    assert create_response.json()["image_tag"] is None
    assert create_response.json()["container_id"] is None
    assert create_response.json()["error_message"] is None

    deployment_id = create_response.json()["id"]
    deployment = await test_db_session.get(DeploymentModel, uuid.UUID(deployment_id))
    assert deployment is not None

    tag = image_tag(application_id, "9c1e4b7a2f8d3e6c5b0a9f8e7d6c5b4a3f2e1d0c")
    container_id = "6f1d0c2b9a8e7d3c" * 4
    error_message = "The deployment failed unexpectedly."
    deployment.image_tag = tag
    deployment.container_id = container_id
    deployment.error_message = error_message
    await test_db_session.commit()
    test_db_session.expire_all()

    response = await authenticated_client.get(f"/deployments/{deployment_id}")
    assert response.status_code == 200
    assert response.json()["image_tag"] == tag
    assert response.json()["container_id"] == container_id
    assert response.json()["error_message"] == error_message


@pytest.mark.anyio
async def test_a_status_write_based_on_a_stale_read_raises(
    committed_sessions: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
) -> None:
    async with committed_sessions() as first, committed_sessions() as second:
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

    recorded = await recorded_status(committed_sessions, committed_deployment_id)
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
    committed_sessions: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
    path: tuple[DeploymentStatus, ...],
) -> None:
    async with committed_sessions() as session:
        deployment = await session.get(DeploymentModel, committed_deployment_id)
        assert deployment is not None
        for status in path:
            deployment.status = status
            await session.commit()

    final_status = path[-1]
    async with committed_sessions() as session:
        deployment = await session.get(DeploymentModel, committed_deployment_id)
        assert deployment is not None
        for status in DeploymentStatus:
            with pytest.raises(
                InvalidTransitionError,
                match=f"A deployment cannot move from {final_status} to {status}",
            ):
                deployment.status = status
        assert deployment.status == final_status

    recorded = await recorded_status(committed_sessions, committed_deployment_id)
    assert recorded == final_status
