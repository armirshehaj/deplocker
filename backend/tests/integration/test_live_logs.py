import asyncio
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import uvicorn
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.core.cache import redis
from app.core.database import get_db_session
from app.main import app
from app.models import ApplicationModel, DeploymentModel
from app.schemas.auth import SessionData, UserRole
from app.schemas.deployments import DeploymentLogResponse, DeploymentStatus
from app.services.caddy import CaddyService, Route
from app.utils.deployments.logs import DeploymentLogWriter, log_path
from app.utils.deployments.progress import follow_log

pytestmark = pytest.mark.anyio

# How long a test waits for what should happen at once
PATIENCE_SECONDS = 5


@pytest.fixture(autouse=True)
def short_follow_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.utils.deployments.progress.FOLLOW_INTERVAL_SECONDS", 0.02)


class LiveApi:
    """The API on a real server, which the tests' WebSocket client needs. It runs
    on the test's event loop, each connection with a database session of its
    own."""

    def __init__(self, host: str = "127.0.0.1", port: int = 0) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(app, host=host, port=port, lifespan="off", log_config=None)
        )
        self._serving = asyncio.create_task(self.server.serve())

    async def start(self) -> None:
        async with asyncio.timeout(PATIENCE_SECONDS):
            while not self.server.started:
                await asyncio.sleep(0.01)
        _, port = self.server.servers[0].sockets[0].getsockname()
        self.address = f"127.0.0.1:{port}"

    async def stop(self) -> None:
        self.server.should_exit = True
        # Unlike a timeout, leaves the server running when it does not stop, so
        # that the test alone fails
        await asyncio.wait({self._serving}, timeout=PATIENCE_SECONDS)
        assert self._serving.done(), "The API did not stop"

    def follow(
        self,
        deployment_id: uuid.UUID,
        cookie: str | None,
        offset: int = 0,
        origin: str | None = None,
    ) -> connect:
        headers = {}
        if cookie is not None:
            headers["Cookie"] = f"session_id={cookie}"
        if origin is not None:
            headers["Origin"] = origin
        return connect(
            f"ws://{self.address}/deployments/{deployment_id}/logs/live?offset={offset}",
            additional_headers=headers,
        )


@pytest.fixture
def session_per_connection(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> Iterator[None]:
    async def open_session() -> AsyncGenerator[AsyncSession, None]:
        async with committed_session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = open_session
    yield
    app.dependency_overrides.pop(get_db_session, None)


@pytest.fixture
async def api(session_per_connection: None) -> AsyncIterator[LiveApi]:
    api = LiveApi()
    await api.start()
    yield api
    await api.stop()


@pytest.fixture
async def api_behind_caddy(session_per_connection: None) -> AsyncIterator[LiveApi]:
    """The API where the Caddyfile looks for it, at `api:8080`, and reached
    through the test stack's Caddy."""
    api = LiveApi(host="0.0.0.0", port=8080)
    await api.start()
    api.address = "caddy:8082/api"
    yield api
    await api.stop()


async def log_in(user_id: int) -> str:
    """Opens a session for a user, as a login does, and returns its cookie."""
    session_id = str(uuid.uuid4())
    session = SessionData(
        user_id=user_id,
        username="deployer",
        email="deployer@deplocker.com",
        role=UserRole.USER,
        created_at=datetime.now(UTC),
    )
    await redis.client.setex(
        f"session:{session_id}", timedelta(minutes=5), session.model_dump_json()
    )
    return session_id


@pytest.fixture
async def cookie(committed_application: ApplicationModel) -> str:
    """The session cookie of the application's owner."""
    return await log_in(committed_application.project.organization.owner_id)


@pytest.fixture
async def log(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
) -> AsyncIterator[DeploymentLogWriter]:
    """The log of the deployment, whose build has written two lines."""
    path = log_path(committed_deployment_id)
    async with committed_session_factory() as session:
        deployment = await session.get_one(DeploymentModel, committed_deployment_id)
        deployment.log_uri = str(path)
        await session.commit()
    with DeploymentLogWriter(Path(path)) as writer:
        await writer.append("#1 first")
        await writer.append("#2 second")
        yield writer


async def finish(
    session_factory: async_sessionmaker[AsyncSession], deployment_id: uuid.UUID
) -> None:
    async with session_factory() as session:
        deployment = await session.get_one(DeploymentModel, deployment_id)
        deployment.status = DeploymentStatus.FAILED
        await session.commit()


async def receive(connection: ClientConnection) -> DeploymentLogResponse:
    async with asyncio.timeout(PATIENCE_SECONDS):
        return DeploymentLogResponse.model_validate_json(await connection.recv())


async def close_of(connection: ClientConnection) -> tuple[int, str]:
    """The code and reason the server closes a connection with, once no message
    is left."""
    async with asyncio.timeout(PATIENCE_SECONDS):
        with pytest.raises(ConnectionClosed) as closed:
            await connection.recv()
    assert closed.value.rcvd is not None
    return closed.value.rcvd.code, closed.value.rcvd.reason


def texts(read: DeploymentLogResponse) -> list[str]:
    return [line.line for line in read.lines]


async def test_a_client_gets_the_lines_so_far_then_each_new_one_until_the_end(
    api: LiveApi,
    cookie: str,
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
    log: DeploymentLogWriter,
) -> None:
    async with api.follow(committed_deployment_id, cookie) as connection:
        backfill = await receive(connection)
        assert texts(backfill) == ["#1 first", "#2 second"]
        assert backfill.next_offset == log.size
        assert not backfill.complete

        await log.append("#3 third")
        live = await receive(connection)
        assert texts(live) == ["#3 third"]
        assert not live.complete

        await finish(committed_session_factory, committed_deployment_id)
        last = await receive(connection)
        assert texts(last) == []
        assert last.complete
        assert await close_of(connection) == (1000, "")

    # A client that lost its connection after the backfill gets the rest
    async with api.follow(
        committed_deployment_id, cookie, offset=backfill.next_offset
    ) as connection:
        rest = await receive(connection)
        assert texts(rest) == ["#3 third"]
        assert rest.complete
        assert await close_of(connection) == (1000, "")


async def test_a_log_not_yet_started_is_followed_from_its_first_line(
    api: LiveApi,
    cookie: str,
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
) -> None:
    async with api.follow(committed_deployment_id, cookie) as connection:
        async with committed_session_factory() as session:
            deployment = await session.get_one(DeploymentModel, committed_deployment_id)
            deployment.log_uri = str(log_path(committed_deployment_id))
            await session.commit()
        with DeploymentLogWriter(log_path(committed_deployment_id)) as writer:
            await writer.append("#1 first")

        assert texts(await receive(connection)) == ["#1 first"]


async def test_only_a_member_of_the_organization_connects(
    api: LiveApi,
    cookie: str,
    committed_application: ApplicationModel,
    committed_deployment_id: uuid.UUID,
) -> None:
    stranger = await log_in(committed_application.project.organization.owner_id + 1)
    for deployment_id, session_cookie, expected in [
        (committed_deployment_id, None, 401),
        (committed_deployment_id, "expired", 401),
        (committed_deployment_id, stranger, 404),
        (uuid.uuid4(), cookie, 404),
    ]:
        with pytest.raises(InvalidStatus) as refused:
            async with api.follow(deployment_id, session_cookie):
                pass
        assert refused.value.response.status_code == expected


async def test_the_answer_to_a_handshake_carries_a_request_id(
    api: LiveApi, cookie: str, committed_deployment_id: uuid.UUID
) -> None:
    async with api.follow(committed_deployment_id, cookie) as connection:
        assert connection.response is not None
        assert connection.response.headers["X-Request-ID"]

    with pytest.raises(InvalidStatus) as refused:
        async with api.follow(committed_deployment_id, cookie=None):
            pass
    assert refused.value.response.headers["X-Request-ID"]


@pytest.mark.parametrize("origin", ["https://shop.deplocker.com", "null"])
async def test_a_page_of_another_site_is_refused(
    api: LiveApi, cookie: str, committed_deployment_id: uuid.UUID, origin: str
) -> None:
    with pytest.raises(InvalidStatus) as refused:
        async with api.follow(committed_deployment_id, cookie, origin=origin):
            pass
    assert refused.value.response.status_code == 403


async def test_the_web_app_s_own_page_connects(
    api: LiveApi,
    cookie: str,
    committed_deployment_id: uuid.UUID,
    log: DeploymentLogWriter,
) -> None:
    origin = f"http://{api.address}"
    async with api.follow(committed_deployment_id, cookie, origin=origin) as connection:
        assert texts(await receive(connection)) == ["#1 first", "#2 second"]


async def test_a_wrong_offset_closes_the_connection_with_the_reason(
    api: LiveApi,
    cookie: str,
    committed_deployment_id: uuid.UUID,
    log: DeploymentLogWriter,
) -> None:
    async with api.follow(committed_deployment_id, cookie, offset=5) as connection:
        assert await close_of(connection) == (
            1008,
            "Offset 5 is not at the start of a line",
        )


async def test_a_client_that_leaves_a_silent_log_is_noticed(
    api: LiveApi, cookie: str, committed_deployment_id: uuid.UUID
) -> None:
    async with api.follow(committed_deployment_id, cookie):
        assert api.server.server_state.tasks

    async with asyncio.timeout(PATIENCE_SECONDS):
        while api.server.server_state.tasks:
            await asyncio.sleep(0.01)


async def test_the_api_stops_while_a_client_follows_a_silent_log(
    api: LiveApi, cookie: str, committed_deployment_id: uuid.UUID
) -> None:
    async with api.follow(committed_deployment_id, cookie) as connection:
        await api.stop()

        code, _ = await close_of(connection)
        assert code == 1012


@pytest.mark.caddy
async def test_a_log_stays_live_while_caddy_changes_its_routes(
    api_behind_caddy: LiveApi,
    caddy: httpx.AsyncClient,
    cookie: str,
    committed_deployment_id: uuid.UUID,
    log: DeploymentLogWriter,
) -> None:
    async with api_behind_caddy.follow(committed_deployment_id, cookie) as connection:
        assert texts(await receive(connection)) == ["#1 first", "#2 second"]

        # As the success of any deployment does
        await CaddyService(caddy).add_route(
            Route(application_id=uuid.uuid4(), domain="shop.localhost", port=8000)
        )
        await log.append("#3 third")

        assert texts(await receive(connection)) == ["#3 third"]


async def test_no_database_connection_is_held_between_two_reads(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
    log: DeploymentLogWriter,
) -> None:
    async with committed_session_factory() as session:
        async for _ in follow_log(session, committed_deployment_id, 0):
            assert not session.in_transaction()
            break


async def test_following_ends_when_the_deployment_is_deleted(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_deployment_id: uuid.UUID,
    log: DeploymentLogWriter,
) -> None:
    reads = []
    async with committed_session_factory() as session:
        async for read in follow_log(session, committed_deployment_id, 0):
            reads.append(read)
            if len(reads) == 1:
                await finish(committed_session_factory, committed_deployment_id)
                async with committed_session_factory() as other:
                    await other.delete(
                        await other.get_one(DeploymentModel, committed_deployment_id)
                    )
                    await other.commit()

    assert [read.complete for read in reads] == [False, True]
    assert reads[-1].next_offset == log.size
