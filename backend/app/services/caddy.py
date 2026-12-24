import uuid
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import httpx

from app.utils.docker.names import container_name

# The routes of the server that serves the web app and the API, under the name
# Caddy gives the first server of a Caddyfile
ROUTES_PATH = "/config/apps/http/servers/srv0/routes"


class CaddyError(Exception):
    """Caddy could not carry out an operation."""


class CaddyUnavailableError(CaddyError):
    """Caddy's admin API cannot be reached."""

    def __init__(self, reason: object) -> None:
        super().__init__(f"Caddy's admin API is unreachable: {reason}")


class CaddyRequestError(CaddyError):
    """Caddy refused an operation, answering with an error status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class DomainReservedError(CaddyError):
    """The domain is one the platform's own site answers on."""


@dataclass(frozen=True)
class Route:
    """Sends the requests for a domain to a port of an application's
    container."""

    application_id: uuid.UUID
    domain: str
    port: int


class CaddyService:
    """Routes domains to the deployed applications, through Caddy's admin API,
    which `client` reaches. An application has one route at most, marked with
    its container's name; the routes without such a mark are the Caddyfile's,
    and the service leaves them alone."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client

    async def add_route(self, route: Route) -> None:
        """Adds an application's route, in place of the one it had. Raises
        DomainReservedError when the Caddyfile's own site answers on the
        domain."""
        if route.domain.lower() in await self._site_domains():
            raise DomainReservedError(f"{route.domain} is the platform's own domain")

        config = _route_config(route)
        try:
            await self._call("PATCH", f"/id/{config['@id']}", config)
        except CaddyRequestError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            # First in the list: in development the Caddyfile's site answers on
            # every domain, so a route after it would never be reached
            await self._call("PUT", f"{ROUTES_PATH}/0", config)

    async def remove_route(self, application_id: uuid.UUID) -> bool:
        """Removes an application's route. Returns whether it had one; one
        already gone is not an error."""
        try:
            await self._call("DELETE", f"/id/{container_name(application_id)}")
        except CaddyRequestError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return False
        return True

    async def find_route(self, application_id: uuid.UUID) -> Route | None:
        """An application's route, or None when it has none."""
        try:
            response = await self._call("GET", f"/id/{container_name(application_id)}")
        except CaddyRequestError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            return None
        return _read_route(response.json())

    async def list_routes(self) -> list[Route]:
        """The applications' routes."""
        return [
            _read_route(config) for config in await self._routes() if "@id" in config
        ]

    async def _site_domains(self) -> set[str]:
        """The domains the Caddyfile's own site names, in lowercase."""
        return {
            domain.lower()
            for config in await self._routes()
            if "@id" not in config
            for matcher in config.get("match", [])
            for domain in matcher.get("host", [])
        }

    async def _routes(self) -> list[dict[str, Any]]:
        """Every route Caddy holds, as its configuration states it."""
        response = await self._call("GET", ROUTES_PATH)
        return response.json() or []

    async def _call(
        self, method: str, path: str, config: dict[str, Any] | None = None
    ) -> httpx.Response:
        """Caddy's answer to a request. Raises CaddyUnavailableError when none
        comes, and CaddyRequestError when it is a refusal."""
        try:
            response = await self.client.request(method, path, json=config)
        except httpx.TransportError as error:
            raise CaddyUnavailableError(str(error) or type(error).__name__) from error
        if response.is_error:
            raise CaddyRequestError(response.status_code, response.text.strip())
        return response


def _route_config(route: Route) -> dict[str, Any]:
    """`route` as Caddy's configuration states it."""
    container = container_name(route.application_id)
    return {
        "@id": container,
        "match": [{"host": [route.domain]}],
        "handle": [
            {
                "handler": "reverse_proxy",
                "upstreams": [{"dial": f"{container}:{route.port}"}],
            }
        ],
        "terminal": True,
    }


def _read_route(config: dict[str, Any]) -> Route:
    """The route `_route_config` turned into `config`."""
    return Route(
        application_id=uuid.UUID(config["@id"].removeprefix("deplocker-app-")),
        domain=config["match"][0]["host"][0],
        port=int(config["handle"][0]["upstreams"][0]["dial"].rpartition(":")[2]),
    )
