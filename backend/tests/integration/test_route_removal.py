import logging
import uuid
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient, Response

from app.services.caddy import Route
from tests.deployment_fakes import FakeCaddyService

pytestmark = pytest.mark.anyio

OTHER_ROUTE = Route(uuid.uuid4(), "other.deplocker.com", 8000)


async def test_deleting_an_application_removes_its_route(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    fake_caddy: FakeCaddyService,
) -> None:
    application_id = uuid.UUID(application_create_test.json()["id"])
    await fake_caddy.add_route(Route(application_id, "deplocker-api.armir.dev", 8000))
    await fake_caddy.add_route(OTHER_ROUTE)

    response = await authenticated_client.delete(f"/applications/{application_id}")

    assert response.status_code == 204
    assert list(fake_caddy.routes.values()) == [OTHER_ROUTE]


async def test_deleting_a_project_removes_its_applications_routes(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    application_factory: Callable[..., Awaitable[Response]],
    fake_caddy: FakeCaddyService,
) -> None:
    first = application_create_test.json()
    second = (
        await application_factory(
            name="Deplocker web app",
            description="Deplocker Frontend",
            git_url="https://github.com/armir-eng/deplocker-ui",
            env_vars={},
            domain="deplocker-ui.armir.dev",
        )
    ).json()
    for application in (first, second):
        await fake_caddy.add_route(
            Route(uuid.UUID(application["id"]), application["domain"], 8000)
        )
    await fake_caddy.add_route(OTHER_ROUTE)

    response = await authenticated_client.delete(f"/projects/{first['project_id']}")

    assert response.status_code == 204
    assert list(fake_caddy.routes.values()) == [OTHER_ROUTE]


async def test_an_application_is_deleted_without_caddy(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    fake_caddy: FakeCaddyService,
    caplog: pytest.LogCaptureFixture,
) -> None:
    application_id = application_create_test.json()["id"]
    fake_caddy.unreachable = True

    with caplog.at_level(logging.ERROR, logger="app.utils.routing.caddy"):
        response = await authenticated_client.delete(f"/applications/{application_id}")

    assert response.status_code == 204
    assert (
        await authenticated_client.get(f"/applications/{application_id}")
    ).status_code == 404
    assert (
        f"The route of deleted application {application_id} was not removed"
        in caplog.text
    )
