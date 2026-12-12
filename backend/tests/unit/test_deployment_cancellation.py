import asyncio
import logging
from collections.abc import Awaitable, Callable

import pytest

from app.utils.deployments.cancellation import (
    StopRequestedError,
    cancel_when,
    run_to_completion,
)

pytestmark = pytest.mark.anyio

# How often the watcher asks, in these tests
INTERVAL = 0.01


def answers(*replies: bool | Exception) -> Callable[[], Awaitable[bool]]:
    """A question whose answers are `replies`, in order, the last one repeated:
    an exception is raised rather than returned."""
    remaining = list(replies)

    async def ask() -> bool:
        reply = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return ask


async def wait_forever() -> None:
    await asyncio.Event().wait()


async def test_a_block_asked_to_stop_raises_stop_requested() -> None:
    async def run() -> int:
        with pytest.raises(StopRequestedError):
            async with cancel_when(answers(False, False, True), INTERVAL):
                await wait_forever()
        task = asyncio.current_task()
        assert task is not None
        return task.cancelling()

    assert await asyncio.create_task(run()) == 0


async def test_a_cancellation_from_elsewhere_goes_on() -> None:
    async def run() -> None:
        async with cancel_when(answers(False), INTERVAL):
            await wait_forever()

    task = asyncio.create_task(run())
    await asyncio.sleep(INTERVAL * 3)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_cancellation_from_elsewhere_with_the_watchers_goes_on() -> None:
    task: asyncio.Task[None]

    async def stop_and_shut_down() -> bool:
        # The API stops as the watcher finds the block asked to stop
        task.cancel()
        return True

    async def run() -> None:
        async with cancel_when(stop_and_shut_down, INTERVAL):
            await wait_forever()

    task = asyncio.create_task(run())

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_an_error_of_the_blocks_own_leaves_no_cancellation() -> None:
    async def run() -> int:
        with pytest.raises(RuntimeError, match="refused"):
            async with cancel_when(answers(True), INTERVAL):
                try:
                    await wait_forever()
                except asyncio.CancelledError:
                    raise RuntimeError("The write was refused") from None
        # No cancellation is left to land at the next await
        await asyncio.sleep(0)
        task = asyncio.current_task()
        assert task is not None
        return task.cancelling()

    assert await asyncio.create_task(run()) == 0


async def test_a_question_that_fails_is_logged_and_asked_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        with pytest.raises(StopRequestedError):
            async with cancel_when(
                answers(ConnectionError("The database is out of reach"), True),
                INTERVAL,
            ):
                await wait_forever()

    with caplog.at_level(logging.ERROR, logger="app.utils.deployments.cancellation"):
        await asyncio.create_task(run())

    assert "Whether to stop could not be read" in caplog.text
    assert "The database is out of reach" in caplog.text


async def test_a_write_runs_to_its_end_through_a_cancellation() -> None:
    release = asyncio.Event()
    written: list[str] = []

    async def write() -> None:
        await release.wait()
        written.append("row")

    caller = asyncio.create_task(run_to_completion(write()))
    await asyncio.sleep(0)
    caller.cancel()
    await asyncio.sleep(0)
    assert not caller.done()

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert written == ["row"]


async def test_a_write_that_fails_through_a_cancellation_is_its_cause() -> None:
    release = asyncio.Event()

    async def write() -> None:
        await release.wait()
        raise ConnectionError("The connection was lost")

    caller = asyncio.create_task(run_to_completion(write()))
    await asyncio.sleep(0)
    caller.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError) as cancellation:
        await caller
    assert isinstance(cancellation.value.__cause__, ConnectionError)


async def test_a_write_left_alone_returns_its_result() -> None:
    async def write() -> str:
        return "committed"

    assert await run_to_completion(write()) == "committed"
