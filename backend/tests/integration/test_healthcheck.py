import asyncio

import pytest
from httpx import AsyncClient

from app.routers import healthcheck
from tests.deployment_fakes import FakeDockerService


@pytest.mark.anyio
async def test_health_reports_every_dependency(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"database": "ok", "cache": "ok", "docker": "ok"},
    }


@pytest.mark.anyio
async def test_an_unreachable_daemon_degrades_the_health(
    client: AsyncClient, fake_docker: FakeDockerService
) -> None:
    fake_docker.unreachable = True

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json() == {
        "status": "degraded",
        "checks": {
            "database": "ok",
            "cache": "ok",
            "docker": "Error: Docker daemon is unreachable: Connection refused",
        },
    }


@pytest.mark.anyio
async def test_a_daemon_that_never_answers_degrades_the_health(
    client: AsyncClient,
    fake_docker: FakeDockerService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never_answer() -> str:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(fake_docker, "daemon_version", never_answer)
    monkeypatch.setattr(healthcheck, "DAEMON_CHECK_TIMEOUT_SECONDS", 0.1)

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json()["checks"]["docker"] == (
        "Error: Docker daemon gave no answer within 0.1s"
    )
