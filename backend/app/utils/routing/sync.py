import asyncio
import logging
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.caddy import CaddyError, CaddyService, CaddyUnavailableError, Route

logger = logging.getLogger(__name__)

# How often the API compares Caddy's routes with the database: the longest an
# application stays unreachable after Caddy restarts
SYNC_INTERVAL_SECONDS = 10.0


@dataclass
class RouteSync:
    """What a sync changed in Caddy, and the error of each change Caddy
    refused."""

    added: list[Route] = field(default_factory=list)
    removed: list[Route] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


async def sync_routes(
    session_factory: async_sessionmaker[AsyncSession], caddy: CaddyService
) -> RouteSync:
    """Gives Caddy the route each application's record says it went live with,
    and removes the routes no record names. An application whose deployment may be
    going live is left alone, since its route changes before its record does. A
    change Caddy refuses is reported and the others still apply; Caddy being out
    of reach raises CaddyUnavailableError."""
    # Caddy is read before the database: in the other order, a deployment going
    # live in between would have its new route replaced by its former one
    held = {route.application_id: route for route in await caddy.list_routes()}
    async with session_factory() as session:
        recorded = await _recorded_routes(session)
        going_live = set(
            await session.scalars(
                select(DeploymentModel.application_id).where(
                    DeploymentModel.status == DeploymentStatus.HEALTH_CHECKING
                )
            )
        )

    sync = RouteSync()
    for application_id, route in held.items():
        if application_id in recorded or application_id in going_live:
            continue
        try:
            await caddy.remove_route(application_id)
            sync.removed.append(route)
        except CaddyUnavailableError:
            raise
        except CaddyError as error:
            sync.errors.append(f"{route.domain}: {error}")
    for application_id, route in recorded.items():
        if held.get(application_id) == route or application_id in going_live:
            continue
        try:
            await caddy.add_route(route)
            sync.added.append(route)
        except CaddyUnavailableError:
            raise
        except CaddyError as error:
            sync.errors.append(f"{route.domain}: {error}")
    return sync


async def keep_routes_synced(
    session_factory: async_sessionmaker[AsyncSession],
    caddy: CaddyService,
    interval: float = SYNC_INTERVAL_SECONDS,
) -> None:
    """Syncs the routes at once, then every `interval` seconds until cancelled. An
    error is left for the next sync to retry, and logged only when it differs from
    the last sync's."""
    reported = ""
    while True:
        try:
            sync = await sync_routes(session_factory, caddy)
        except Exception as error:
            problem = f"{type(error).__name__}: {error}"
        else:
            problem = "; ".join(sync.errors)
            if sync.added or sync.removed:
                logger.info(
                    "Synced Caddy's routes: %d added, %d removed",
                    len(sync.added),
                    len(sync.removed),
                )
        if problem and problem != reported:
            logger.error("Caddy's routes are out of sync: %s", problem)
        reported = problem
        await asyncio.sleep(interval)


async def _recorded_routes(session: AsyncSession) -> dict[uuid.UUID, Route]:
    """The route each deployed application went live with, by the application's
    id."""
    rows = await session.execute(
        select(
            ApplicationModel.id,
            ApplicationModel.routed_domain,
            ApplicationModel.routed_port,
        )
    )
    return {
        application_id: Route(application_id, domain, port)
        for application_id, domain, port in rows
        if domain is not None and port is not None
    }
