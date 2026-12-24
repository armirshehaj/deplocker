import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import app
from app.models import ApplicationModel, DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.caddy import CaddyService
from app.services.deployment import DeploymentService
from app.services.deployment_pipeline import DeploymentPipeline
from app.services.deployment_runner import DeploymentRunner
from app.services.docker import DockerService
from app.utils.deployments.runner import get_deployment_runner
from app.utils.routing.caddy import get_caddy_service
from tests.deployment_fakes import FakeCaddyService, FakeDockerService, FakeGitService

pytestmark = pytest.mark.anyio


async def test_a_started_deployment_runs_to_success(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    async with committed_session_factory() as session:
        deployment = await DeploymentService(session).create_deployment(
            committed_application.id
        )
    runner = DeploymentRunner(
        DeploymentPipeline(
            committed_session_factory,
            FakeGitService(),
            FakeDockerService(),
            FakeCaddyService(),
        )
    )

    runner.start(deployment.id)
    await asyncio.gather(*runner.tasks)

    async with committed_session_factory() as session:
        recorded = await session.get_one(DeploymentModel, deployment.id)
    assert recorded.status == DeploymentStatus.SUCCESS
    assert not runner.tasks


async def test_the_error_of_a_failed_deployment_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    pipeline = AsyncMock(spec=DeploymentPipeline)
    pipeline.execute.side_effect = RuntimeError("The disk is full")
    runner = DeploymentRunner(pipeline)
    deployment_id = uuid.uuid4()

    with caplog.at_level(logging.ERROR, logger="app.services.deployment_runner"):
        runner.start(deployment_id)
        await asyncio.gather(*runner.tasks)

    assert f"Deployment {deployment_id} failed" in caplog.text
    assert "The disk is full" in caplog.text


async def test_the_lines_logged_during_a_deployment_carry_its_id(
    log_records: list[logging.LogRecord],
) -> None:
    async def deploy(deployment_id: uuid.UUID) -> None:
        # In a task of its own, as the pipeline's cleanup is
        await asyncio.create_task(report())

    async def report() -> None:
        logging.getLogger("app.services.docker").warning("In the pipeline")
        raise RuntimeError("The disk is full")

    pipeline = AsyncMock(spec=DeploymentPipeline)
    pipeline.execute.side_effect = deploy
    runner = DeploymentRunner(pipeline)
    first, second = uuid.uuid4(), uuid.uuid4()

    # At the same time, so that neither may take the other's id
    runner.start(first)
    runner.start(second)
    await asyncio.gather(*runner.tasks)
    logging.getLogger("app").warning("After them")

    *during, after = log_records
    assert sorted(str(record.__dict__["deployment_id"]) for record in during) == (
        sorted([str(first), str(second)] * 2)
    )
    assert "deployment_id" not in after.__dict__


async def test_shutdown_waits_until_each_running_deployment_has_stopped() -> None:
    started = asyncio.Event()
    stopped = []

    async def run_until_cancelled(deployment_id: uuid.UUID) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Cleaning up takes a moment too
            await asyncio.sleep(0.01)
            stopped.append(deployment_id)

    pipeline = AsyncMock(spec=DeploymentPipeline)
    pipeline.execute.side_effect = run_until_cancelled
    runner = DeploymentRunner(pipeline)
    deployment_id = uuid.uuid4()
    runner.start(deployment_id)

    async with asyncio.timeout(5):
        await started.wait()
        await runner.shutdown()

    assert stopped == [deployment_id]


async def test_the_lifespan_fails_interrupted_deployments_and_stops_running_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, syncing = asyncio.Event(), asyncio.Event()
    events = []

    @asynccontextmanager
    async def recorded_client() -> AsyncIterator[None]:
        yield
        events.append("Docker client closed")

    async def run_until_cancelled(
        pipeline: DeploymentPipeline, deployment_id: uuid.UUID
    ) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("deployment stopped")

    async def sync_until_cancelled(*arguments: object) -> None:
        syncing.set()
        try:
            await asyncio.Event().wait()
        finally:
            events.append("route sync stopped")

    monkeypatch.setattr("app.main.keep_routes_synced", sync_until_cancelled)
    monkeypatch.setattr("app.main.ensure_schema_is_current", AsyncMock())
    monkeypatch.setattr("app.main.docker_client", recorded_client)
    monkeypatch.setattr(
        "app.main.DockerService", lambda client: AsyncMock(spec=DockerService)
    )

    async def finish_interrupted_deployments(pipeline: DeploymentPipeline) -> int:
        events.append("interrupted deployments finished")
        return 0

    monkeypatch.setattr(DeploymentPipeline, "execute", run_until_cancelled)
    monkeypatch.setattr(
        DeploymentPipeline,
        "finish_interrupted_deployments",
        finish_interrupted_deployments,
    )

    async with asyncio.timeout(5), app.router.lifespan_context(app) as state:
        request = Request({"type": "http", "state": state})
        assert isinstance(get_caddy_service(request), CaddyService)
        runner = get_deployment_runner(request)
        runner.start(uuid.uuid4())
        await started.wait()
        await syncing.wait()

    assert events == [
        "interrupted deployments finished",
        "deployment stopped",
        "route sync stopped",
        "Docker client closed",
    ]
