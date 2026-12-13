import asyncio
import uuid
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentStatus, LogLine
from app.services.deployment import DeploymentService

# How often the follower reads a deployment's record and log
FOLLOW_INTERVAL_SECONDS = 0.5


async def follow_deployment(
    session_factory: async_sessionmaker[AsyncSession],
    deployment_id: uuid.UUID,
    pipeline: asyncio.Future[None],
) -> AsyncIterator[DeploymentStatus | LogLine]:
    """Each new status of a deployment and each new line of its log, as a client
    polling them sees them: both are read every half second while `pipeline`
    runs, and once more after it ends. A phase shorter than that interval may
    pass unseen."""
    shown = None
    offset = 0
    while True:
        finished = pipeline.done()
        async with session_factory() as session:
            deployment = await session.get_one(DeploymentModel, deployment_id)
            lines, offset = await DeploymentService(session).read_log(
                deployment, offset
            )

        events: list[DeploymentStatus | LogLine] = list(lines)
        if deployment.status != shown:
            shown = deployment.status
            # The log holds the build's output, all written before the deployment
            # moves past building: its lines follow the building status and
            # precede any later one
            if shown == DeploymentStatus.BUILDING:
                events.insert(0, shown)
            else:
                events.append(shown)
        for event in events:
            yield event

        if finished:
            return
        await asyncio.wait({pipeline}, timeout=FOLLOW_INTERVAL_SECONDS)
