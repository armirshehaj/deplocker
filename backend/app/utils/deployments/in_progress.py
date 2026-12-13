from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.utils.deployments.transitions import TERMINAL_STATUSES


async def deployment_in_progress(
    db_session: AsyncSession, *conditions: ColumnElement[bool]
) -> bool:
    """Whether a deployment of an application matching `conditions`, such as
    `ApplicationModel.project_id == project_id`, has not finished: checked before
    deleting them, since a pipeline is still at work on it. The applications'
    rows stay locked until the session's transaction ends, so a deployment
    requested meanwhile waits for the delete."""
    await db_session.execute(
        select(ApplicationModel.id).where(*conditions).with_for_update()
    )
    deployment_id = await db_session.scalar(
        select(DeploymentModel.id)
        .join(DeploymentModel.application)
        .where(DeploymentModel.status.not_in(TERMINAL_STATUSES), *conditions)
        .limit(1)
    )
    return deployment_id is not None
