import asyncio
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.core.database import get_db_session
from app.main import app
from app.models import ApplicationModel, DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.deployment import DeploymentFinishedError, DeploymentService
from app.services.deployment_pipeline import DeploymentPipeline
from app.services.deployment_runner import DeploymentRunner
from app.utils.auth.shared import get_current_session
from app.utils.deployments.logs import DeploymentLogWriter, log_path
from app.utils.deployments.runner import get_deployment_runner
from app.utils.deployments.transitions import (
    TERMINAL_STATUSES,
    InvalidTransitionError,
)
from app.utils.docker.names import image_tag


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
async def test_a_deploy_request_during_a_deployment_is_refused(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    deployment_runner: MagicMock,
) -> None:
    application_id = application_create_test.json()["id"]
    first_id = await deploy(authenticated_client, application_id)

    response = await authenticated_client.post(f"/applications/{application_id}/deploy")

    assert response.status_code == 409
    assert response.json() == {"detail": "This application is already deploying"}
    deployment_runner.start.assert_called_once_with(uuid.UUID(first_id))


# The statuses of a deployment that succeeds, in the order it goes through them
SUCCESSFUL_PATH = (
    DeploymentStatus.PENDING,
    DeploymentStatus.CLONING,
    DeploymentStatus.BUILDING,
    DeploymentStatus.DEPLOYING,
    DeploymentStatus.HEALTH_CHECKING,
    DeploymentStatus.SUCCESS,
)


@pytest.mark.anyio
@pytest.mark.parametrize("status", list(DeploymentStatus), ids=str)
async def test_an_application_deploys_again_once_its_deployment_has_finished(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
    status: DeploymentStatus,
) -> None:
    application_id = application_create_test.json()["id"]
    deployment = await test_db_session.get_one(
        DeploymentModel, uuid.UUID(await deploy(authenticated_client, application_id))
    )
    # A failure or a cancellation may follow the pending status at once
    if status in SUCCESSFUL_PATH:
        path = SUCCESSFUL_PATH[1 : SUCCESSFUL_PATH.index(status) + 1]
    else:
        path = (status,)
    for step in path:
        deployment.status = step
        await test_db_session.commit()

    response = await authenticated_client.post(f"/applications/{application_id}/deploy")

    assert response.status_code == (202 if status in TERMINAL_STATUSES else 409)


@pytest.mark.anyio
async def test_of_two_simultaneous_deploy_requests_one_is_refused(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    async def session_per_request() -> AsyncGenerator[AsyncSession, None]:
        async with committed_session_factory() as session:
            yield session

    # Each request has a session, and so a transaction, of its own, as in the
    # API; the application's owner makes both
    owner_id = committed_application.project.organization.owner_id
    app.dependency_overrides[get_db_session] = session_per_request
    app.dependency_overrides[get_current_session] = lambda: {"user_id": owner_id}
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost:8080"
        ) as client:
            responses = await asyncio.gather(
                *(
                    client.post(f"/applications/{committed_application.id}/deploy")
                    for _ in range(2)
                )
            )
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        app.dependency_overrides.pop(get_current_session, None)

    assert sorted(response.status_code for response in responses) == [202, 409]
    async with committed_session_factory() as session:
        deployments = await session.scalar(
            select(func.count()).select_from(DeploymentModel)
        )
    assert deployments == 1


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
async def test_a_deployments_times_are_sent_in_utc(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    deployment = await test_db_session.get_one(
        DeploymentModel, uuid.UUID(deployment_id)
    )
    deployment.started_at = datetime(2026, 12, 28, 20, 15, 55)
    deployment.cancel_requested_at = datetime(2026, 12, 28, 20, 16, 10)
    deployment.completed_at = datetime(2026, 12, 28, 20, 16, 12)
    await test_db_session.commit()

    response = await authenticated_client.get(f"/deployments/{deployment_id}")

    assert response.status_code == 200
    shown = response.json()
    assert shown["started_at"] == "2026-12-28T20:15:55Z"
    assert shown["cancel_requested_at"] == "2026-12-28T20:16:10Z"
    assert shown["completed_at"] == "2026-12-28T20:16:12Z"


@pytest.mark.anyio
async def test_an_organizations_deployments_are_listed_newest_first(
    authenticated_client: AsyncClient,
    default_organization_id: uuid.UUID,
    application_create_test: Response,
    application_factory: Callable[..., Awaitable[Response]],
    test_db_session: AsyncSession,
    finish_deployment: Callable[[str], Awaitable[None]],
) -> None:
    api = application_create_test.json()
    storefront = (
        await application_factory(
            name="Storefront",
            description="The shop's website.",
            git_url="https://github.com/deployer/storefront",
            env_vars={"PAYMENT_KEY": "not-a-real-key"},
            domain="storefront.deplocker.com",
        )
    ).json()

    # Neither the order they are recorded in nor its reverse, with the
    # applications' deployments interleaved
    started = [
        (api, datetime(2026, 12, 30, 10)),
        (storefront, datetime(2026, 12, 30, 11)),
        (api, datetime(2026, 12, 30, 12)),
        (storefront, datetime(2026, 12, 30, 9)),
    ]
    for application, started_at in started:
        deployment_id = await deploy(authenticated_client, application["id"])
        deployment = await test_db_session.get_one(
            DeploymentModel, uuid.UUID(deployment_id)
        )
        # By hand: now() is the same throughout a test, which is one transaction
        deployment.started_at = started_at
        await finish_deployment(deployment_id)

    response = await authenticated_client.get(
        "/deployments", params={"org_id": str(default_organization_id)}
    )

    assert response.status_code == 200
    project = {"id": api["project_id"], "name": "Deplocker"}
    api_shown = {"id": api["id"], "name": "Deplocker API", "project": project}
    storefront_shown = {
        "id": storefront["id"],
        "name": "Storefront",
        "project": project,
    }
    assert [
        (deployment["started_at"], deployment["application"])
        for deployment in response.json()
    ] == [
        ("2026-12-30T12:00:00Z", api_shown),
        ("2026-12-30T11:00:00Z", storefront_shown),
        ("2026-12-30T10:00:00Z", api_shown),
        ("2026-12-30T09:00:00Z", storefront_shown),
    ]
    assert "env_vars" not in response.text


@pytest.mark.anyio
async def test_a_listed_deployment_that_failed_carries_its_message_and_commit(
    authenticated_client: AsyncClient,
    default_organization_id: uuid.UUID,
    application_create_test: Response,
    test_db_session: AsyncSession,
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    recorded = {
        "commit_hash": "9c1e4b7a2f8d3e6c5b0a9f8e7d6c5b4a3f2e1d0c",
        "commit_subject": "Serve the API over HTTPS",
        "error_message": "The new version exited with status 1",
    }
    deployment = await test_db_session.get_one(
        DeploymentModel, uuid.UUID(deployment_id)
    )
    for field, value in recorded.items():
        setattr(deployment, field, value)
    deployment.status = DeploymentStatus.FAILED
    await test_db_session.commit()

    response = await authenticated_client.get(
        "/deployments", params={"org_id": str(default_organization_id)}
    )

    assert response.status_code == 200
    (listed,) = response.json()
    assert listed["id"] == deployment_id
    assert listed["status"] == "failed"
    assert {field: listed[field] for field in recorded} == recorded


@pytest.mark.anyio
async def test_an_organization_lists_none_of_another_ones_deployments(
    authenticated_client: AsyncClient,
    default_organization_id: uuid.UUID,
    application_create_test: Response,
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    # The same user owns both organizations
    created = await authenticated_client.post(
        "/orgs/create", json={"name": "Second organization"}
    )
    assert created.status_code == 200

    listed = {}
    for organization_id in (str(default_organization_id), created.json()["id"]):
        response = await authenticated_client.get(
            "/deployments", params={"org_id": organization_id}
        )
        assert response.status_code == 200
        listed[organization_id] = [item["id"] for item in response.json()]

    assert listed == {
        str(default_organization_id): [deployment_id],
        created.json()["id"]: [],
    }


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


async def deploy(client: AsyncClient, application_id: str) -> str:
    """Deploys an application through the API, and returns the deployment's id."""
    response = await client.post(f"/applications/{application_id}/deploy")
    assert response.status_code == 202
    deployment_id: str = response.json()["id"]
    return deployment_id


async def write_log(
    session: AsyncSession, deployment_id: str, *lines: str
) -> DeploymentLogWriter:
    """Records a log file for a deployment, as its build does, holding `lines`."""
    deployment = await session.get_one(DeploymentModel, uuid.UUID(deployment_id))
    deployment.log_uri = str(log_path(deployment.id))
    await session.commit()
    with DeploymentLogWriter(Path(deployment.log_uri)) as log:
        for line in lines:
            await log.append(line)
    return log


@pytest.mark.anyio
async def test_a_client_reads_a_deployment_log_after_its_last_offset(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    logs_url = f"/deployments/{deployment_id}/logs"

    # Before the build starts, the log holds nothing
    response = await authenticated_client.get(logs_url)
    assert response.status_code == 200
    assert response.json() == {"lines": [], "next_offset": 0, "complete": False}

    await write_log(test_db_session, deployment_id, "#1 first", "#2 second")
    response = await authenticated_client.get(logs_url)
    first_read = response.json()
    assert [line["line"] for line in first_read["lines"]] == ["#1 first", "#2 second"]
    assert all(line["logged_at"].endswith("Z") for line in first_read["lines"])
    assert first_read["complete"] is False

    deployment = await test_db_session.get_one(
        DeploymentModel, uuid.UUID(deployment_id)
    )
    with DeploymentLogWriter(Path(str(deployment.log_uri))) as log:
        await log.append("#3 third")
    deployment.status = DeploymentStatus.CANCELLED
    await test_db_session.commit()

    response = await authenticated_client.get(
        logs_url, params={"offset": first_read["next_offset"]}
    )
    second_read = response.json()
    assert [line["line"] for line in second_read["lines"]] == ["#3 third"]
    assert second_read["complete"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("offset", [-1, 5])
async def test_a_log_read_from_a_wrong_offset_is_refused(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
    offset: int,
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    await write_log(test_db_session, deployment_id, "#1 first")

    response = await authenticated_client.get(
        f"/deployments/{deployment_id}/logs", params={"offset": offset}
    )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_deleting_a_deployment_removes_its_log(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
    finish_deployment: Callable[[str], Awaitable[None]],
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    log = await write_log(test_db_session, deployment_id, "#1 first")
    await finish_deployment(deployment_id)

    response = await authenticated_client.delete(f"/deployments/{deployment_id}")

    assert response.status_code == 204
    assert not log.path.exists()


@pytest.mark.anyio
async def test_deleting_an_application_removes_its_deployments_logs(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
    finish_deployment: Callable[[str], Awaitable[None]],
) -> None:
    application_id = application_create_test.json()["id"]
    logs = []
    for _ in range(2):
        deployment_id = await deploy(authenticated_client, application_id)
        logs.append(await write_log(test_db_session, deployment_id, "#1 first"))
        await finish_deployment(deployment_id)

    response = await authenticated_client.delete(f"/applications/{application_id}")

    assert response.status_code == 204
    assert not any(log.path.exists() for log in logs)


@pytest.mark.anyio
async def test_deleting_a_project_removes_its_deployments_logs(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
    finish_deployment: Callable[[str], Awaitable[None]],
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    log = await write_log(test_db_session, deployment_id, "#1 first")
    await finish_deployment(deployment_id)

    response = await authenticated_client.delete(
        f"/projects/{application_create_test.json()['project_id']}"
    )

    assert response.status_code == 204
    assert not log.path.exists()


@pytest.mark.anyio
async def test_a_cancel_of_a_deployment_in_progress_is_recorded_once(
    authenticated_client: AsyncClient, application_create_test: Response
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )

    first = await authenticated_client.post(f"/deployments/{deployment_id}/cancel")
    second = await authenticated_client.post(f"/deployments/{deployment_id}/cancel")

    assert first.status_code == 202
    deployment = first.json()
    # The pipeline records the deployment cancelled, once it has stopped
    assert deployment["status"] == "pending"
    assert deployment["cancel_requested_at"] is not None
    assert deployment["completed_at"] is None
    assert second.status_code == 202
    assert second.json()["cancel_requested_at"] == deployment["cancel_requested_at"]


@pytest.mark.anyio
async def test_a_finished_deployment_is_not_cancelled(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    finish_deployment: Callable[[str], Awaitable[None]],
) -> None:
    deployment_id = await deploy(
        authenticated_client, application_create_test.json()["id"]
    )
    await finish_deployment(deployment_id)

    response = await authenticated_client.post(f"/deployments/{deployment_id}/cancel")

    assert response.status_code == 409
    assert response.json() == {"detail": "The deployment has already finished"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "meanwhile",
    [DeploymentStatus.CLONING, DeploymentStatus.FAILED, None],
    ids=["moved-on", "finished", "deleted"],
)
async def test_a_cancel_reads_a_deployment_that_changed_meanwhile_again(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
    meanwhile: DeploymentStatus | None,
) -> None:
    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, committed_deployment_id)
        # The deployment moves on, finishes or is deleted after the cancel has
        # read it
        async with committed_session_factory() as other_session:
            changed = await other_session.get_one(
                DeploymentModel, committed_deployment_id
            )
            if meanwhile is None:
                await other_session.delete(changed)
            else:
                changed.status = meanwhile
            await other_session.commit()

        service = DeploymentService(session)
        finished = meanwhile is None or meanwhile in TERMINAL_STATUSES
        if finished:
            with pytest.raises(DeploymentFinishedError):
                await service.cancel_deployment(deployment)
        else:
            await service.cancel_deployment(deployment)

    async with committed_session_factory() as session:
        recorded = await session.get(DeploymentModel, committed_deployment_id)
    if meanwhile is None:
        assert recorded is None
    else:
        assert recorded is not None
        assert recorded.status == meanwhile
        assert (recorded.cancel_requested_at is None) == finished


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("resource", "detail"),
    [
        ("deployments", "The deployment is in progress; cancel it first"),
        (
            "applications",
            "A deployment of this application is in progress; cancel it first",
        ),
        ("projects", "A deployment in this project is in progress; cancel it first"),
    ],
)
async def test_nothing_that_holds_a_deployment_in_progress_is_deleted(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    test_db_session: AsyncSession,
    resource: str,
    detail: str,
) -> None:
    application = application_create_test.json()
    deployment_id = await deploy(authenticated_client, application["id"])
    # A deployment whose cancel was requested is in progress until its pipeline
    # has stopped
    await authenticated_client.post(f"/deployments/{deployment_id}/cancel")
    ids = {
        "deployments": deployment_id,
        "applications": application["id"],
        "projects": application["project_id"],
    }

    response = await authenticated_client.delete(f"/{resource}/{ids[resource]}")

    assert response.status_code == 409
    assert response.json() == {"detail": detail}
    assert await test_db_session.get(DeploymentModel, uuid.UUID(deployment_id))
