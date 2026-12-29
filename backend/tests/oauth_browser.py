"""The browser's side of an OAuth2 login, played by the test client, which keeps
the cookies the API sets, the login's `state` among them.
"""

from urllib.parse import parse_qs, urlparse

from httpx import AsyncClient, Response


async def start_login(client: AsyncClient, provider: str) -> str:
    """Opens the provider's login route, as the login page does, and returns the
    `state` the API sends the provider."""
    response = await client.get(f"/auth/{provider}/login", follow_redirects=False)
    return parse_qs(urlparse(response.headers["location"]).query)["state"][0]


async def call_back(client: AsyncClient, provider: str, **params: str) -> Response:
    """Starts a login, then returns from the provider with `params` and that
    login's `state`, unless `params` gives another."""
    state = await start_login(client, provider)
    return await client.get(
        f"/auth/{provider}/callback",
        params={"state": state, **params},
        follow_redirects=False,
    )
