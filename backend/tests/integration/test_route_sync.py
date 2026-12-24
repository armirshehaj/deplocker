"""The sync that gives Caddy the routes the applications' records name."""

import asyncio
import logging
import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ApplicationModel, DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.caddy import (
    CaddyService,
    CaddyUnavailableError,
    DomainReservedError,
    Route,
)
from app.utils.routing.sync import RouteSync, keep_routes_synced, sync_routes
from tests.deployment_fakes import FakeCaddyService

pytestmark = pytest.mark.anyio

ORPHAN = Route(uuid.uuid4(), "orphan.deplocker.com", 8000)


@pytest.fixture
async def live_route(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> Route:
    """The route `committed_application` went live with. Its domain and port have
    changed since, and wait for the next deployment."""
    route = Route(committed_application.id, "live.deplocker.com", 8000)
    async with committed_session_factory() as session:
        application = await session.get_one(ApplicationModel, committed_application.id)
        application.routed_domain = route.domain
        application.routed_port = route.port
        await session.commit()
    return route


async def deploy_until(
    session_factory: async_sessionmaker[AsyncSession],
    application_id: uuid.UUID,
    last: DeploymentStatus,
) -> None:
    """Records a deployment of the application that has reached `last`."""
    async with session_factory() as session:
        deployment = DeploymentModel(application_id=application_id)
        session.add(deployment)
        await session.commit()
        for status in (
            DeploymentStatus.CLONING,
            DeploymentStatus.BUILDING,
            DeploymentStatus.DEPLOYING,
            DeploymentStatus.HEALTH_CHECKING,
        ):
            deployment.status = status
            await session.commit()
            if status is last:
                return


async def test_a_missing_route_is_added_as_the_application_went_live(
    committed_session_factory: async_sessionmaker[AsyncSession], live_route: Route
) -> None:
    caddy = FakeCaddyService()

    sync = await sync_routes(committed_session_factory, caddy)

    assert sync == RouteSync(added=[live_route])
    assert list(caddy.routes.values()) == [live_route]


async def test_a_route_that_differs_is_replaced_and_an_orphan_removed(
    committed_session_factory: async_sessionmaker[AsyncSession], live_route: Route
) -> None:
    caddy = FakeCaddyService(
        Route(live_route.application_id, "former.deplocker.com", 3000), ORPHAN
    )

    sync = await sync_routes(committed_session_factory, caddy)

    assert sync == RouteSync(added=[live_route], removed=[ORPHAN])
    assert list(caddy.routes.values()) == [live_route]


async def test_an_application_never_deployed_gets_no_route(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
) -> None:
    caddy = FakeCaddyService()

    assert await sync_routes(committed_session_factory, caddy) == RouteSync()
    assert caddy.routes == {}


async def test_a_deployment_going_live_keeps_the_route_it_set(
    committed_session_factory: async_sessionmaker[AsyncSession], live_route: Route
) -> None:
    going_live = Route(live_route.application_id, "storefront.deplocker.com", 3000)
    caddy = FakeCaddyService(going_live)
    await deploy_until(
        committed_session_factory,
        live_route.application_id,
        DeploymentStatus.HEALTH_CHECKING,
    )

    assert await sync_routes(committed_session_factory, caddy) == RouteSync()
    assert list(caddy.routes.values()) == [going_live]


async def test_a_building_application_gets_its_route_back(
    committed_session_factory: async_sessionmaker[AsyncSession], live_route: Route
) -> None:
    caddy = FakeCaddyService()
    await deploy_until(
        committed_session_factory, live_route.application_id, DeploymentStatus.BUILDING
    )

    await sync_routes(committed_session_factory, caddy)

    assert list(caddy.routes.values()) == [live_route]


async def test_a_refused_route_is_reported_and_the_others_still_apply(
    committed_session_factory: async_sessionmaker[AsyncSession],
    live_route: Route,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caddy = FakeCaddyService(ORPHAN)

    async def refuse(route: Route) -> None:
        raise DomainReservedError(f"{route.domain} is the platform's own domain")

    monkeypatch.setattr(caddy, "add_route", refuse)

    sync = await sync_routes(committed_session_factory, caddy)

    assert sync.removed == [ORPHAN]
    assert sync.errors == [
        "live.deplocker.com: live.deplocker.com is the platform's own domain"
    ]


async def test_caddy_out_of_reach(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    caddy = FakeCaddyService()
    caddy.unreachable = True

    with pytest.raises(CaddyUnavailableError):
        await sync_routes(committed_session_factory, caddy)


async def test_the_routes_come_back_once_caddy_does(
    committed_session_factory: async_sessionmaker[AsyncSession],
    live_route: Route,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def until_routed() -> None:
        async with asyncio.timeout(5):
            while list(caddy.routes.values()) != [live_route]:
                await asyncio.sleep(0.01)

    caddy = FakeCaddyService()
    caddy.unreachable = True

    with caplog.at_level(logging.ERROR, logger="app.utils.routing.sync"):
        syncing = asyncio.create_task(
            keep_routes_synced(committed_session_factory, caddy, interval=0.01)
        )
        try:
            # Several syncs fail alike, and are logged once
            await asyncio.sleep(0.1)
            assert caplog.text.count("Caddy's routes are out of sync") == 1
            caddy.unreachable = False
            await until_routed()
            # As when Caddy restarts
            caddy.routes.clear()
            await until_routed()
        finally:
            syncing.cancel()
            await asyncio.gather(syncing, return_exceptions=True)


@pytest.mark.caddy
async def test_the_routes_come_back_after_the_caddyfile_is_reloaded(
    committed_session_factory: async_sessionmaker[AsyncSession],
    live_route: Route,
    caddy: httpx.AsyncClient,
) -> None:
    service = CaddyService(caddy)
    before = (await caddy.get("/config/")).json()
    await sync_routes(committed_session_factory, service)
    assert await service.list_routes() == [live_route]
    # What `caddy reload` does: the whole configuration, as the Caddyfile gives it
    (await caddy.post("/load", json=before)).raise_for_status()
    assert await service.list_routes() == []

    sync = await sync_routes(committed_session_factory, service)

    assert sync == RouteSync(added=[live_route])
    assert await service.list_routes() == [live_route]
