import logging
import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.utils.docker.service import get_docker_service

pytestmark = pytest.mark.anyio

# Its route logs a line of its own
REJECTED_CALLBACK = "/auth/github/callback?code=code&state=forged"


def request_ids(records: list[logging.LogRecord]) -> list[str | None]:
    return [record.__dict__.get("request_id") for record in records]


async def test_every_line_of_a_request_carries_the_id_the_response_returns(
    client: AsyncClient, log_records: list[logging.LogRecord]
) -> None:
    await client.get(REJECTED_CALLBACK, headers={"X-Request-ID": "callback-1"})
    response = await client.get("/projects", headers={"X-Request-ID": "projects-2"})

    assert response.status_code == 401
    assert response.headers["X-Request-ID"] == "projects-2"
    assert request_ids(log_records) == ["callback-1", "projects-2"]
    assert [record.name for record in log_records] == [
        "app.routers.auth.github_oauth",
        "app.middlewares.logging_handler",
    ]


async def test_a_request_without_an_id_gets_one_of_its_own(
    client: AsyncClient,
) -> None:
    first, second = [
        (await client.get("/health")).headers["X-Request-ID"] for _ in range(2)
    ]

    assert uuid.UUID(first) != uuid.UUID(second)


@pytest.mark.parametrize("unusable", ["", "a" * 129, "two words", 'quoted"', "é"])
async def test_an_unusable_id_is_replaced(client: AsyncClient, unusable: str) -> None:
    response = await client.get("/health", headers={b"X-Request-ID": unusable.encode()})

    assert uuid.UUID(response.headers["X-Request-ID"])


async def test_a_request_that_fails_unexpectedly_returns_its_id(
    client: AsyncClient, log_records: list[logging.LogRecord]
) -> None:
    def fail() -> None:
        raise RuntimeError("The disk is full")

    app.dependency_overrides[get_docker_service] = fail

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://localhost:8080",
    ) as browser:
        response = await browser.get("/health", headers={"X-Request-ID": "failing-3"})

    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert response.headers["X-Request-ID"] == "failing-3"
    (line,) = log_records
    assert line.getMessage() == "Request failed: The disk is full"
    assert line.__dict__["request_id"] == "failing-3"
    assert line.__dict__["path"] == "/health"
