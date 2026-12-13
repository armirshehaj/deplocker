import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.database import Base
from app.schemas.deployments import DeploymentStatus
from app.utils.deployments.transitions import InvalidTransitionError, can_transition

# The index that allows an application one deployment in progress at a time
IN_PROGRESS_INDEX = "uq_deployments_application_id_in_progress"


class DeploymentModel(Base):
    __tablename__ = "deployments"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    application_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("applications.id"), index=True
    )
    # Changes only by assignment on a loaded deployment, never by a bulk UPDATE,
    # which would bypass both the state machine and the version check
    status: Mapped[DeploymentStatus] = mapped_column(
        Enum(DeploymentStatus), nullable=False, default=DeploymentStatus.PENDING
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime, default=func.now(), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # When a cancel was asked for: the pipeline running the deployment then stops,
    # cleans up and records it cancelled
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    commit_hash: Mapped[str] = mapped_column(String(40), nullable=True)
    commit_subject: Mapped[str | None] = mapped_column(Text, nullable=True)

    # The image built from the commit, and the container started from it, whose
    # Docker id is 64 hex characters
    image_tag: Mapped[str | None] = mapped_column(String(255), nullable=True)
    container_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # The path of the log file holding the build's output, and its size in bytes
    log_uri: Mapped[str | None] = mapped_column(String(255), nullable=True)
    log_size: Mapped[int | None] = mapped_column(nullable=True)

    application: Mapped["ApplicationModel"] = relationship(back_populates="deployments")  # type: ignore[name-defined]

    __table_args__ = (
        # Serves an application's deployments, most recent first
        Index("ix_deployments_app_started", "application_id", "started_at"),
        # Unique among the deployments that have not finished: the condition
        # names TERMINAL_STATUSES as the column stores them, by member name
        Index(
            IN_PROGRESS_INDEX,
            "application_id",
            unique=True,
            postgresql_where=text("status NOT IN ('SUCCESS', 'FAILED', 'CANCELLED')"),
        ),
    )

    # The status is the row's version: an UPDATE or DELETE applies only while the
    # row still holds the status this session read, and raises StaleDataError
    # otherwise, so no write rests on an outdated status
    __mapper_args__ = {"version_id_col": status, "version_id_generator": False}  # noqa: RUF012

    @validates("status")
    def validate_status(self, key: str, status: DeploymentStatus) -> DeploymentStatus:
        """Refuses a status the state machine forbids after the one the database
        holds, as this session last read or wrote it."""
        # As the version, the status is loaded before any assignment. The history
        # keeps it as unchanged, then as deleted once reassigned; a deployment not
        # yet recorded has none.
        history = inspect(self).attrs.status.history
        recorded = next(iter(history.deleted or history.unchanged), None)
        if not can_transition(recorded, status):
            raise InvalidTransitionError(recorded, status)
        return status
