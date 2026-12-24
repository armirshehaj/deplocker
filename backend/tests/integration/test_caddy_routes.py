import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiodocker
import httpx
import pytest

from app.core.caddy import caddy_client
from app.services.caddy import ROUTES_PATH, CaddyService, DomainReservedError, Route
from app.services.docker import DockerService, ResourceLimits

pytestmark = [pytest.mark.caddy, pytest.mark.anyio]

# The test stack's Caddy, where docker-compose.test.yml has it serve
CADDY_URL = "http://caddy:8082"

# A web server answering on port 8000 with a page of its own
WEB_SERVER = """\
FROM busybox:1.36
RUN mkdir /www && echo hello from deplocker > /www/index.html
CMD ["httpd", "-f", "-p", "8000", "-h", "/www"]
"""


@pytest.fixture
async def caddy() -> AsyncIterator[httpx.AsyncClient]:
    """A client of Caddy's admin API, whose routes are put back after the
    test."""
    async with caddy_client() as client:
        before = (await client.get(ROUTES_PATH)).json()
        yield client
        (await client.patch(ROUTES_PATH, json=before)).raise_for_status()


async def site_routes(caddy: httpx.AsyncClient) -> list[Any]:
    """The routes of the Caddyfile's own site."""
    routes = (await caddy.get(ROUTES_PATH)).json()
    return [route for route in routes if "@id" not in route]


async def test_add_list_and_remove(caddy: httpx.AsyncClient) -> None:
    service = CaddyService(caddy)
    site = await site_routes(caddy)
    shop = Route(uuid.uuid4(), "shop.deplocker.com", 3000)
    blog = Route(uuid.uuid4(), "blog.deplocker.com", 8000)

    await service.add_route(shop)
    await service.add_route(blog)
    routes = await service.list_routes()
    assert len(routes) == 2
    assert set(routes) == {shop, blog}

    assert await service.remove_route(shop.application_id)
    assert await service.list_routes() == [blog]
    assert await site_routes(caddy) == site


async def test_adding_a_route_twice(caddy: httpx.AsyncClient) -> None:
    service = CaddyService(caddy)
    route = Route(uuid.uuid4(), "shop.deplocker.com", 3000)

    await service.add_route(route)
    await service.add_route(route)

    assert await service.list_routes() == [route]


async def test_a_changed_domain_and_port_replace_the_route(
    caddy: httpx.AsyncClient,
) -> None:
    service = CaddyService(caddy)
    application_id = uuid.uuid4()
    moved = Route(application_id, "store.deplocker.com", 8000)

    await service.add_route(Route(application_id, "shop.deplocker.com", 3000))
    await service.add_route(moved)

    assert await service.list_routes() == [moved]


async def test_removing_a_route_already_gone(caddy: httpx.AsyncClient) -> None:
    assert not await CaddyService(caddy).remove_route(uuid.uuid4())


async def test_the_sites_own_domain_is_refused(caddy: httpx.AsyncClient) -> None:
    # The site as in production, where it answers on a domain of its own
    site = {
        "match": [{"host": ["deplocker.armir.dev"]}],
        "handle": [{"handler": "static_response", "body": "the web app"}],
    }
    (await caddy.patch(ROUTES_PATH, json=[site])).raise_for_status()
    service = CaddyService(caddy)

    with pytest.raises(DomainReservedError):
        await service.add_route(Route(uuid.uuid4(), "Deplocker.armir.dev", 3000))

    assert await service.list_routes() == []


@pytest.mark.docker
async def test_requests_for_the_domain_reach_the_container(
    caddy: httpx.AsyncClient,
    docker: aiodocker.Docker,
    application_id: uuid.UUID,
    build: Callable[[str], Awaitable[str]],
) -> None:
    image = await build(WEB_SERVER)
    containers = DockerService(docker)
    await containers.run_container(
        application_id, image, {}, ResourceLimits(memory_mb=64, cpus=0.5)
    )
    await containers.wait_until_serving(application_id, 8000)
    service = CaddyService(caddy)

    async def page(domain: str) -> httpx.Response:
        async with httpx.AsyncClient() as visitor:
            return await visitor.get(CADDY_URL, headers={"Host": domain})

    await service.add_route(Route(application_id, "shop.deplocker.com", 8000))

    assert (await page("shop.deplocker.com")).text == "hello from deplocker\n"
    # The web app, which this stack leaves out, still gets every other domain
    assert (await page("deplocker.com")).status_code == httpx.codes.BAD_GATEWAY

    await service.remove_route(application_id)

    assert (await page("shop.deplocker.com")).status_code == httpx.codes.BAD_GATEWAY
