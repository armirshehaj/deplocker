"""record a deployment's image, container and failure reason

Revision ID: f7f37b6b012a
Revises: 6d2f9a41c8e3
Create Date: 2026-11-27 16:23:23.600554

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f7f37b6b012a"
down_revision: str | Sequence[str] | None = "6d2f9a41c8e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "deployments", sa.Column("image_tag", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "deployments", sa.Column("container_id", sa.String(length=64), nullable=True)
    )
    op.add_column("deployments", sa.Column("error_message", sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("deployments", "error_message")
    op.drop_column("deployments", "container_id")
    op.drop_column("deployments", "image_tag")
