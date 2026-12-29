from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import BaseModel

from app.utils.times.utc import UtcDatetime


class Answer(BaseModel):
    time: UtcDatetime | None


@pytest.mark.parametrize(
    ("time", "sent"),
    [
        (datetime(2026, 12, 28, 20, 15, 55, 767398), "2026-12-28T20:15:55.767398Z"),
        (datetime(2026, 12, 28, 20, 15, 55, tzinfo=UTC), "2026-12-28T20:15:55Z"),
        (
            datetime(2026, 12, 28, 21, 15, 55, tzinfo=timezone(timedelta(hours=1))),
            "2026-12-28T20:15:55Z",
        ),
        (None, None),
    ],
    ids=["without a zone", "in UTC", "in another zone", "null"],
)
def test_a_time_is_sent_in_utc(time: datetime | None, sent: str | None) -> None:
    assert Answer(time=time).model_dump(mode="json") == {"time": sent}
