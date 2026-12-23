"""allow one deployment in progress per application

Revision ID: 0bb5c8833ec3
Revises: 55aedd38df79
Create Date: 2026-12-11 17:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0bb5c8833ec3"
down_revision: str | Sequence[str] | None = "55aedd38df79"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "uq_deployments_application_id_in_progress"

# A deployment that has not finished, by the status names the column stores
IN_PROGRESS = "status NOT IN ('SUCCESS', 'FAILED', 'CANCELLED')"
INTERRUPTED = "The deployment was interrupted before it finished; deploy again."


def upgrade() -> None:
    """Upgrade schema."""
    # The index allows an application one unfinished deployment, so the others
    # are recorded as interrupted. The one kept, which the API's startup cleanup
    # fails, is the latest to have reached the deploying phase, else the latest,
    # so that the cleanup removes the container it started
    op.execute(
        sa.text(
            f"""
            UPDATE deployments
            SET status = 'FAILED',
                error_message = :interrupted,
                completed_at = now()
            WHERE {IN_PROGRESS}
              AND id NOT IN (
                  SELECT DISTINCT ON (application_id) id
                  FROM deployments
                  WHERE {IN_PROGRESS}
                  ORDER BY application_id,
                           status IN ('DEPLOYING', 'HEALTH_CHECKING') DESC,
                           started_at DESC
              )
            """
        ).bindparams(interrupted=INTERRUPTED)
    )
    op.create_index(
        INDEX,
        "deployments",
        ["application_id"],
        unique=True,
        postgresql_where=sa.text(IN_PROGRESS),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(
        INDEX, table_name="deployments", postgresql_where=sa.text(IN_PROGRESS)
    )
