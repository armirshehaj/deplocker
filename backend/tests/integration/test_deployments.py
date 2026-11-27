import uuid

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import DeploymentModel
from app.services.deployment import DeploymentService
from app.services.git import Commit
from app.utils.docker.names import image_tag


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
