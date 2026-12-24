from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import anyio
import jwt
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner, Result

from app.cli import app
from app.core.conf import settings
from app.models import UserModel
from app.utils.auth.confirmation import CONFIRMATION_WINDOW

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("command_database")]

EMAIL = "john+deplocker@example.com"


async def confirmation_link(identifier: str) -> Result:
    """Runs the command in a thread: it starts an event loop, which cannot run
    inside the test's."""
    return await anyio.to_thread.run_sync(
        lambda: CliRunner().invoke(app, ["auth", "confirmation-link", identifier])
    )


async def sign_up(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    is_active: bool = False,
    created_at: datetime | None = None,
) -> None:
    async with session_factory() as session:
        session.add(
            UserModel(
                username="john",
                email=EMAIL,
                full_name="John Doe",
                password="not-a-real-hash",
                is_active=is_active,
                created_at=created_at or datetime.now(),
            )
        )
        await session.commit()


async def test_prints_a_working_link(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await sign_up(committed_session_factory)

    result = await confirmation_link("john")

    assert result.exit_code == 0
    query = parse_qs(urlparse(result.stdout.split()[1]).query)
    assert query["email"] == [EMAIL]
    token = jwt.decode(
        query["token"][0], settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
    )
    assert token["sub"] == EMAIL


async def test_refuses_an_unknown_account(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    result = await confirmation_link("john")

    assert result.exit_code == 1
    assert "No account uses john" in result.stderr


async def test_refuses_a_confirmed_account(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await sign_up(committed_session_factory, is_active=True)

    result = await confirmation_link(EMAIL)

    assert result.exit_code == 1
    assert "already confirmed" in result.stderr


async def test_refuses_a_released_account(
    committed_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await sign_up(
        committed_session_factory,
        created_at=datetime.now() - CONFIRMATION_WINDOW - timedelta(minutes=1),
    )

    result = await confirmation_link(EMAIL)

    assert result.exit_code == 1
    assert "not confirmed within 24 hours" in result.stderr
