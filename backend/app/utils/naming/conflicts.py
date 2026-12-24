from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.utils.database.constraints import violated_constraint

# The constraints that keep a name or slug unique within its scope (see the
# models). Any other constraint failing is not a naming conflict.
NAME_CONSTRAINTS = frozenset(
    {
        "uq_projects_organization_id_name",
        "uq_projects_organization_id_slug",
        "uq_applications_project_id_name",
        "uq_applications_project_id_slug",
        "ix_organizations_slug",
    }
)


# Keeps a domain unique across all applications
DOMAIN_CONSTRAINT = "ix_applications_domain"


async def commit_unless_name_taken(
    db_session: AsyncSession, detail: str, domain_detail: str | None = None
) -> None:
    """Commit, answering 409 with `detail` if a name or slug is already taken,
    or with `domain_detail` if an application's domain is.

    The constraint decides rather than a lookup beforehand, so a concurrent
    request taking the same name in between still gets a 409, not a 500.
    """
    try:
        await db_session.commit()
    except IntegrityError as exc:
        constraint = violated_constraint(exc)
        if constraint == DOMAIN_CONSTRAINT and domain_detail is not None:
            detail = domain_detail
        elif constraint not in NAME_CONSTRAINTS:
            raise

        await db_session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=detail
        ) from exc
