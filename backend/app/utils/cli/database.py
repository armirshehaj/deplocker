from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import async_engine, async_session


@asynccontextmanager
async def database_session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """The API's session factory, for a command that reads or writes records.
    The connections its sessions open belong to the command's event loop, so they
    are closed on exit, before that loop closes."""
    try:
        yield async_session
    finally:
        await async_engine.dispose()
