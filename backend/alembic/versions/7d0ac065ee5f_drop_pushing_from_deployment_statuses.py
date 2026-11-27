"""drop pushing from deployment statuses

Revision ID: 7d0ac065ee5f
Revises: f7f37b6b012a
Create Date: 2026-11-27 16:47:27.902120

"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "7d0ac065ee5f"
down_revision: str | Sequence[str] | None = "f7f37b6b012a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The type stores the names of DeploymentStatus's members, in their order
STATUSES_WITH_PUSHING = (
    "PENDING",
    "CLONING",
    "BUILDING",
    "PUSHING",
    "DEPLOYING",
    "HEALTH_CHECKING",
    "SUCCESS",
    "FAILED",
    "CANCELLED",
)
STATUSES_WITHOUT_PUSHING = tuple(
    status for status in STATUSES_WITH_PUSHING if status != "PUSHING"
)


def rebuild_status_type(statuses: tuple[str, ...]) -> None:
    """Replaces the type `deploymentstatus` with one holding `statuses`, since
    Postgres cannot remove a value from an enum type, and converts each
    deployment's status to the value of the same name."""
    op.execute("ALTER TYPE deploymentstatus RENAME TO deploymentstatus_old")
    status_type = postgresql.ENUM(*statuses, name="deploymentstatus")
    status_type.create(op.get_bind())
    op.alter_column(
        "deployments",
        "status",
        type_=status_type,
        existing_nullable=False,
        postgresql_using="status::text::deploymentstatus",
    )
    op.execute("DROP TYPE deploymentstatus_old")


def upgrade() -> None:
    """Upgrade schema."""
    # No deployment is pushing: nothing ever recorded that status.
    rebuild_status_type(STATUSES_WITHOUT_PUSHING)


def downgrade() -> None:
    """Downgrade schema."""
    rebuild_status_type(STATUSES_WITH_PUSHING)
