"""record the route an application went live with

Revision ID: c2f86b1d94e7
Revises: afc3fd631ac7
Create Date: 2026-12-24 20:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c2f86b1d94e7"
down_revision: str | Sequence[str] | None = "afc3fd631ac7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "applications", sa.Column("routed_domain", sa.String(255), nullable=True)
    )
    op.add_column("applications", sa.Column("routed_port", sa.Integer(), nullable=True))
    # The applications already deployed: their current domain and port are the
    # closest record of the ones they went live with
    op.execute(
        "UPDATE applications SET routed_domain = domain, routed_port = port "
        "WHERE container_id IS NOT NULL"
    )
    op.create_unique_constraint(
        "uq_applications_routed_domain", "applications", ["routed_domain"]
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("uq_applications_routed_domain", "applications", type_="unique")
    op.drop_column("applications", "routed_port")
    op.drop_column("applications", "routed_domain")
