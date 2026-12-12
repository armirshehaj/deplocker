"""The `state` that ties an OAuth2 callback to the browser that started the login."""

from urllib.parse import parse_qs, urlparse

import pytest
from httpx import AsyncClient, Response

from app.utils.auth.shared import OAUTH_STATE_COOKIE
from tests.oauth_browser import call_back, start_login

PROVIDERS = ["github", "google"]


def _rejected(response: Response) -> bool:
    error = parse_qs(urlparse(response.headers["location"]).query).get("error")
    return error == ["invalid_state"] and "session_id" not in response.cookies


@pytest.mark.anyio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_login_keeps_the_state_it_sends(
    client: AsyncClient, provider: str
) -> None:
    state = await start_login(client, provider)

    assert client.cookies[OAUTH_STATE_COOKIE] == state


@pytest.mark.anyio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_callback_without_a_state(client: AsyncClient, provider: str) -> None:
    await start_login(client, provider)

    response = await client.get(
        f"/auth/{provider}/callback",
        params={"code": "valid-auth-code"},
        follow_redirects=False,
    )

    assert _rejected(response)


@pytest.mark.anyio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_callback_with_another_state(client: AsyncClient, provider: str) -> None:
    response = await call_back(
        client, provider, code="valid-auth-code", state="forged-state"
    )

    assert _rejected(response)


@pytest.mark.anyio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_callback_in_a_browser_that_did_not_start_the_login(
    client: AsyncClient, provider: str
) -> None:
    """Someone starts a login in their own browser and sends the callback link,
    with its genuine state, to another person."""

    state = await start_login(client, provider)
    client.cookies.clear()

    response = await client.get(
        f"/auth/{provider}/callback",
        params={"code": "valid-auth-code", "state": state},
        follow_redirects=False,
    )

    assert _rejected(response)


@pytest.mark.anyio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_state_serves_one_callback(client: AsyncClient, provider: str) -> None:
    state = await start_login(client, provider)
    params = {"error": "access_denied", "state": state}

    await client.get(
        f"/auth/{provider}/callback", params=params, follow_redirects=False
    )
    replayed = await client.get(
        f"/auth/{provider}/callback", params=params, follow_redirects=False
    )

    assert OAUTH_STATE_COOKIE not in client.cookies
    assert _rejected(replayed)
