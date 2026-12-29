from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator


def in_utc(time: datetime) -> datetime:
    """`time` in UTC, with its zone. One without a zone, as the database holds
    them, is already in UTC."""
    if time.tzinfo is None:
        return time.replace(tzinfo=UTC)
    return time.astimezone(UTC)


# A time the API sends in UTC, ending in `Z`, so that a client in any zone reads
# the same moment
UtcDatetime = Annotated[datetime, AfterValidator(in_utc)]
