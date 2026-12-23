from sqlalchemy.exc import IntegrityError


def violated_constraint(error: IntegrityError) -> str | None:
    """The name of the constraint or unique index a write violated, if the
    database reported one."""
    # asyncpg's own error, which names the constraint, is the DBAPI error's cause
    cause = error.orig.__cause__ if error.orig is not None else None
    return getattr(cause, "constraint_name", None)
