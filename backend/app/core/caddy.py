import httpx

from app.core.conf import settings

# How long Caddy may take to answer a call
CADDY_TIMEOUT_SECONDS = 10


def caddy_client() -> httpx.AsyncClient:
    """A client of Caddy's admin API, at the socket docker-compose.yml shares
    between the caddy and api containers. It holds connections on the event loop
    it is used on until it is closed, as `async with caddy_client()` does."""
    return httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(
            uds=str(settings.CADDY_ADMIN_SOCKET),
            # Caddy restarts its admin API with each change to its configuration,
            # so a connection kept from an earlier call may be closed
            limits=httpx.Limits(max_keepalive_connections=0),
        ),
        base_url="http://caddy",
        timeout=CADDY_TIMEOUT_SECONDS,
    )
