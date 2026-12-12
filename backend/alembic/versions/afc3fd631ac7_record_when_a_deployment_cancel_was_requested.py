"""record when a deployment's cancel was requested

Revision ID: afc3fd631ac7
Revises: 0bb5c8833ec3
Create Date: 2026-12-11 19:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "afc3fd631ac7"
down_revision: str | Sequence[str] | None = "0bb5c8833ec3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "deployments",
        sa.Column("cancel_requested_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("deployments", "cancel_requested_at")
