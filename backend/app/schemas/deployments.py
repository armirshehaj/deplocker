import uuid
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel

from app.utils.times.utc import UtcDatetime


class DeploymentStatus(StrEnum):
    PENDING = "pending"

    # Pipeline steps, in order
    CLONING = "cloning"
    BUILDING = "building"
    DEPLOYING = "deploying"  # Starting the new version beside the running one
    HEALTH_CHECKING = "health_checking"

    # Terminal states
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"  # By the user


class DeploymentResponse(BaseModel):
    id: uuid.UUID
    application_id: uuid.UUID
    status: DeploymentStatus
    started_at: UtcDatetime | None = None
    completed_at: UtcDatetime | None = None
    cancel_requested_at: UtcDatetime | None = None
    commit_hash: str | None = None
    commit_subject: str | None = None
    image_tag: str | None = None
    container_id: str | None = None
    error_message: str | None = None


class LogLine(BaseModel):
    """A line of a deployment's output, with the time it was written."""

    logged_at: datetime
    line: str


class DeploymentLogResponse(BaseModel):
    """The lines of a deployment's log after the offset asked for. The next read
    asks for `next_offset`; once `complete` is true, no line follows."""

    lines: list[LogLine]
    next_offset: int
    complete: bool
