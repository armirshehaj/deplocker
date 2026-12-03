"""hold environment variables as text

Revision ID: 55aedd38df79
Revises: 7d0ac065ee5f
Create Date: 2026-12-01 16:20:15.321175

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "55aedd38df79"
down_revision: str | Sequence[str] | None = "7d0ac065ee5f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # An update that set the variables to null stored JSON null: it becomes an
    # empty object, which holds no variables either.
    op.execute(
        "UPDATE applications SET env_vars = '{}' WHERE json_typeof(env_vars) = 'null'"
    )
    # Removes each variable whose value is null, which holds no value, and rewrites
    # any other value that is not text into its JSON text: false becomes "false",
    # 4 becomes "4", and an object or array the text that wrote it. Text values
    # stay as they are. An application left with no variables holds an empty object.
    op.execute(
        """
        UPDATE applications
        SET env_vars = COALESCE(
          (
            SELECT json_object_agg(
              key,
              CASE WHEN json_typeof(value) = 'string' THEN value
                   ELSE to_json(value::text)
              END
            )
            FROM json_each(env_vars)
            WHERE json_typeof(value) <> 'null'
          ),
          '{}'
        )
        WHERE json_typeof(env_vars) = 'object'
          AND EXISTS (
            SELECT 1 FROM json_each(env_vars) WHERE json_typeof(value) <> 'string'
          )
        """
    )


def downgrade() -> None:
    """Downgrade schema."""
    # The values' earlier types and the removed variables are not recorded, so the
    # variables stay as they are.
    pass
