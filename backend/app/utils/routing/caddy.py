import logging
import uuid
from collections.abc import Iterable

from fastapi import Request

from app.services.caddy import CaddyError, CaddyService

logger = logging.getLogger(__name__)


def get_caddy_service(request: Request) -> CaddyService:
    """The API's Caddy service, which its lifespan creates."""
    caddy: CaddyService = request.state.caddy
    return caddy


async def remove_routes(
    caddy: CaddyService, application_ids: Iterable[uuid.UUID]
) -> None:
    """Removes the routes of applications that were deleted. A Caddy error is
    logged, since the applications are gone whatever becomes of their routes."""
    for application_id in application_ids:
        try:
            await caddy.remove_route(application_id)
        except CaddyError:
            logger.exception(
                "The route of deleted application %s was not removed", application_id
            )
