import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.deployments import DeploymentModel
from app.utils.deployments.transitions import TERMINAL_STATUSES

logger = logging.getLogger(__name__)


class StopRequestedError(Exception):
    """A deployment's record asks the pipeline running it to stop: a cancel was
    requested, or another writer finished or deleted the record."""


async def stop_requested(
    session: AsyncSession, deployment_id: uuid.UUID, lock: bool = False
) -> bool:
    """Whether a deployment's record asks its pipeline to stop: a cancel was
    requested, or another writer finished or deleted the record. With `lock`, the
    row stays locked until the session's transaction ends."""
    query = select(DeploymentModel.status, DeploymentModel.cancel_requested_at).where(
        DeploymentModel.id == deployment_id
    )
    if lock:
        query = query.with_for_update()
    row = (await session.execute(query)).first()
    return (
        row is None
        or row.status in TERMINAL_STATUSES
        or row.cancel_requested_at is not None
    )


@asynccontextmanager
async def cancel_when(
    should_stop: Callable[[], Awaitable[bool]], interval: float
) -> AsyncIterator[None]:
    """Cancels the block it wraps once `should_stop`, called every `interval`
    seconds, returns True, and raises StopRequestedError in place of that
    cancellation. A call that fails is logged, and the next one tries again. A
    cancellation from elsewhere, such as the API stopping, goes on as it is."""
    task = asyncio.current_task()
    assert task is not None, "cancel_when runs inside a task"
    asked = False

    async def watch() -> None:
        nonlocal asked
        while not asked:
            await asyncio.sleep(interval)
            try:
                asked = await should_stop()
            except Exception:
                logger.exception("Whether to stop could not be read")
        task.cancel()

    # The cancellations already requested of the task, as it enters the block
    entered = task.cancelling()
    watcher = asyncio.create_task(watch())
    try:
        yield
    except asyncio.CancelledError:
        # The cancellation is the watcher's alone when no other came meanwhile
        if asked and task.uncancel() <= entered:
            raise StopRequestedError("The block was asked to stop") from None
        raise
    except BaseException:
        if asked:
            # The block turned the watcher's cancellation into an error of its own
            task.uncancel()
        raise
    finally:
        watcher.cancel()
        # Lets the watcher close what it opened
        await asyncio.wait([watcher])


async def run_to_completion[T](awaitable: Awaitable[T]) -> T:
    """Awaits `awaitable` to its end even when the task awaiting it is cancelled
    meanwhile, then lets the cancellation go on, with the awaitable's error, if
    any, as its cause. A write wrapped in it is never cut short, so its outcome
    is known."""
    inner = asyncio.ensure_future(awaitable)
    cancelled = False
    while not inner.done():
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            if inner.cancelled():
                raise
            cancelled = True
        except BaseException:
            # The awaitable's own error, raised below
            pass
    if cancelled:
        raise asyncio.CancelledError from inner.exception()
    return inner.result()
