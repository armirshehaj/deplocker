import uuid

import httpx
import pytest

from app.services.caddy import (
    CaddyRequestError,
    CaddyService,
    CaddyUnavailableError,
    Route,
)

pytestmark = pytest.mark.anyio


async def test_a_refusal_carries_caddys_status_and_message() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text='{"error":"loading new config"}\n')

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(refuse), base_url="http://caddy"
    ) as client:
        with pytest.raises(CaddyRequestError, match="loading new config") as refusal:
            await CaddyService(client).remove_route(uuid.uuid4())

    assert refusal.value.status == 500


async def test_a_silent_caddy_is_unavailable() -> None:
    def time_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(time_out), base_url="http://caddy"
    ) as client:
        with pytest.raises(CaddyUnavailableError, match="ReadTimeout"):
            await CaddyService(client).add_route(
                Route(uuid.uuid4(), "shop.deplocker.com", 3000)
            )
