import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.utils.deployments.logs import (
    DeploymentLogWriter,
    InvalidLogOffsetError,
    log_size,
    read_log,
    remove_logs,
)

pytestmark = pytest.mark.anyio


async def test_each_line_is_written_with_the_time_it_arrived(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "deployment.log"
    # Times are written to the millisecond
    before = datetime.now(UTC) - timedelta(milliseconds=1)

    with DeploymentLogWriter(path) as log:
        await log.append("#1 [internal] load build definition from Dockerfile")
        # Readable at once, while the build still runs
        lines, _ = read_log(path, 0)
        assert [line.line for line in lines] == [
            "#1 [internal] load build definition from Dockerfile"
        ]
        await log.append("#2 DONE 0.1s")

    lines, next_offset = read_log(path, 0)
    assert [line.line for line in lines] == [
        "#1 [internal] load build definition from Dockerfile",
        "#2 DONE 0.1s",
    ]
    assert all(before <= line.logged_at <= datetime.now(UTC) for line in lines)
    assert next_offset == log.size == path.stat().st_size
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00 #2 DONE 0\.1s",
        path.read_text().splitlines()[1],
    )


async def test_a_read_goes_on_from_the_offset_the_last_one_reached(
    tmp_path: Path,
) -> None:
    path = tmp_path / "deployment.log"
    with DeploymentLogWriter(path) as log:
        await log.append("first")
        _, offset = read_log(path, 0)
        await log.append("second")

    lines, next_offset = read_log(path, offset)
    assert [line.line for line in lines] == ["second"]
    assert read_log(path, next_offset) == ([], next_offset)


async def test_a_line_still_being_written_waits_for_the_next_read(
    tmp_path: Path,
) -> None:
    path = tmp_path / "deployment.log"
    path.write_bytes(b"2026-12-07T16:21:47.870+00:00 whole\n2026-12-07T16:21:4")

    lines, next_offset = read_log(path, 0)

    assert [line.line for line in lines] == ["whole"]
    assert next_offset == len(b"2026-12-07T16:21:47.870+00:00 whole\n")


def test_a_log_not_yet_created_reads_as_empty(tmp_path: Path) -> None:
    assert read_log(tmp_path / "deployment.log", 0) == ([], 0)


@pytest.mark.parametrize(
    ("offset", "error"),
    [
        (5, "Offset 5 is not at the start of a line"),
        (10**23, f"Offset {10**23} is past the end of the log, at 36 bytes"),
    ],
)
def test_an_offset_inside_a_line_or_past_the_end_is_refused(
    tmp_path: Path, offset: int, error: str
) -> None:
    path = tmp_path / "deployment.log"
    path.write_bytes(b"2026-12-07T16:21:47.870+00:00 whole\n")

    with pytest.raises(InvalidLogOffsetError, match=error):
        read_log(path, offset)


async def test_a_line_holding_a_carriage_return_or_a_form_feed_stays_whole(
    tmp_path: Path,
) -> None:
    path = tmp_path / "deployment.log"
    progress = "#7 1.2 % Total\r  0  1024\r100  2048"

    with DeploymentLogWriter(path) as log:
        await log.append(progress)
        await log.append("a\fb")

    lines, _ = read_log(path, 0)
    assert [line.line for line in lines] == [progress, "a\fb"]


async def test_the_log_stops_at_its_size_limit(tmp_path: Path) -> None:
    path = tmp_path / "deployment.log"

    with DeploymentLogWriter(path, max_bytes=100) as log:
        await log.append("kept")
        await log.append("x" * 100)
        await log.append("dropped too")

    lines, _ = read_log(path, 0)
    assert [line.line for line in lines] == [
        "kept",
        "The log reached 100 bytes; the rest of the output is not kept",
    ]


def test_removing_logs_leaves_out_those_never_created(tmp_path: Path) -> None:
    kept = tmp_path / "kept.log"
    removed = tmp_path / "removed.log"
    kept.touch()
    removed.touch()

    remove_logs([str(removed), str(tmp_path / "never-created.log"), None])

    assert kept.exists()
    assert not removed.exists()


def test_a_log_that_cannot_be_read_has_no_size(tmp_path: Path) -> None:
    # A file stands where the log's directory should be
    directory = tmp_path / "logs"
    directory.touch()

    assert log_size(str(directory / "deployment.log")) is None
