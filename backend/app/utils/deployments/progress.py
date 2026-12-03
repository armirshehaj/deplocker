import asyncio
import uuid
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentStatus

# How often the follower reads a deployment's record
FOLLOW_INTERVAL_SECONDS = 0.5


async def follow_status(
    session_factory: async_sessionmaker[AsyncSession],
    deployment_id: uuid.UUID,
    pipeline: asyncio.Future[None],
) -> AsyncIterator[DeploymentStatus]:
    """Each new status of a deployment, as a client polling its record sees it:
    the record is read every half second while `pipeline` runs, and once more
    after it ends. A phase shorter than that interval may pass unseen."""
    shown = None
    while True:
        finished = pipeline.done()
        async with session_factory() as session:
            deployment = await session.get_one(DeploymentModel, deployment_id)
        if deployment.status != shown:
            shown = deployment.status
            yield shown
        if finished:
            return
        await asyncio.wait({pipeline}, timeout=FOLLOW_INTERVAL_SECONDS)
