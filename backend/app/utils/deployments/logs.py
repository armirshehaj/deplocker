import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Self

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.conf import settings
from app.models.deployments import DeploymentModel
from app.schemas.deployments import LogLine


class InvalidLogOffsetError(ValueError):
    """An offset that is not the start of a line of the log."""


def log_path(deployment_id: uuid.UUID) -> Path:
    """Where a deployment's log file goes."""
    return settings.DEPLOYMENT_LOGS_DIR / f"{deployment_id}.log"


class DeploymentLogWriter:
    """Appends a deployment's output to its log file as it arrives, each line
    preceded by the time it was written: `2026-12-07T16:21:47.870+00:00 #5 DONE
    0.1s`. Each line reaches the file at once, so a reader sees it while the
    build runs. A line that would take the file past `max_bytes`, by default
    DEPLOYMENT_LOG_MAX_BYTES, is replaced by one saying the rest was dropped, and
    nothing is written after it."""

    def __init__(self, path: Path, max_bytes: int | None = None) -> None:
        self.path = path
        self.max_bytes = max_bytes or settings.DEPLOYMENT_LOG_MAX_BYTES
        self.size = 0
        self.full = False
        self._file: BinaryIO | None = None

    def __enter__(self) -> Self:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.open("ab")
        self.size = self._file.tell()
        return self

    def __exit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._file is not None:
            self._file.close()

    async def append(self, line: str) -> None:
        """Writes `line`, unless the file is already full. Async, as a build's
        `on_output` callback is."""
        if self.full:
            return
        entry = self._entry(line)
        if self.size + len(entry) > self.max_bytes:
            self.full = True
            entry = self._entry(
                f"The log reached {self.max_bytes} bytes; the rest of the output "
                "is not kept"
            )
        assert self._file is not None, "append called outside `with`"
        self._file.write(entry)
        self._file.flush()
        self.size += len(entry)

    @staticmethod
    def _entry(line: str) -> bytes:
        logged_at = datetime.now(UTC).isoformat(timespec="milliseconds")
        return f"{logged_at} {line}\n".encode()


def read_log(path: Path, offset: int) -> tuple[list[LogLine], int]:
    """The whole lines of a log file after `offset` bytes, and the offset after
    them, from which the next read goes on. A line still being written waits for
    the next read, and a file not yet created reads as empty. Raises
    InvalidLogOffsetError for an offset past the end of the file or in the middle
    of a line."""
    try:
        with path.open("rb") as file:
            size = path.stat().st_size
            if offset > size:
                raise InvalidLogOffsetError(
                    f"Offset {offset} is past the end of the log, at {size} bytes"
                )
            if offset > 0:
                file.seek(offset - 1)
                if file.read(1) != b"\n":
                    raise InvalidLogOffsetError(
                        f"Offset {offset} is not at the start of a line"
                    )
            data = file.read()
    except FileNotFoundError:
        return [], offset

    end = data.rfind(b"\n") + 1
    lines = []
    # A line break is \n alone: a build line may hold a carriage return or a
    # form feed, which `splitlines` would also break at
    for entry in data[:end].split(b"\n")[:-1]:
        logged_at, _, line = entry.decode(errors="replace").partition(" ")
        lines.append(LogLine(logged_at=datetime.fromisoformat(logged_at), line=line))
    return lines, offset + end


async def deployment_log_uris(
    db_session: AsyncSession, *conditions: ColumnElement[bool]
) -> Sequence[str | None]:
    """The log files of the deployments whose application matches `conditions`,
    such as `ApplicationModel.project_id == project_id`, read before deleting
    them along with it."""
    result = await db_session.scalars(
        select(DeploymentModel.log_uri)
        .join(DeploymentModel.application)
        .where(*conditions)
    )
    return result.all()


def log_size(path: str | None) -> int | None:
    """The size in bytes of a log file, or None when it was never created or
    cannot be read."""
    if path is None:
        return None
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def remove_logs(paths: Iterable[str | None]) -> None:
    """Removes log files, leaving out those never created or already gone."""
    for path in paths:
        if path is not None:
            Path(path).unlink(missing_ok=True)
