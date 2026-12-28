import asyncio
import uuid
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentLogResponse, DeploymentStatus, LogLine
from app.services.deployment import DeploymentService
from app.utils.deployments.transitions import TERMINAL_STATUSES

# How often a follower reads a deployment's record and log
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


async def follow_log(
    db_session: AsyncSession, deployment_id: uuid.UUID, offset: int
) -> AsyncIterator[DeploymentLogResponse]:
    """A deployment's log after `offset` bytes, read every half second until the
    deployment has finished. Each read holds the lines written since the previous
    one, if any, and the last read is `complete`. No database connection is held
    from one read to the next. Raises InvalidLogOffsetError for an offset that is
    not the start of a line."""
    service = DeploymentService(db_session)
    while True:
        deployment = await db_session.get(
            DeploymentModel, deployment_id, populate_existing=True
        )
        # Gives the connection back
        await db_session.commit()

        lines: list[LogLine] = []
        # Only a finished deployment is deleted, and its log with it
        complete = deployment is None or deployment.status in TERMINAL_STATUSES
        if deployment is not None:
            lines, offset = await service.read_log(deployment, offset)
        yield DeploymentLogResponse(lines=lines, next_offset=offset, complete=complete)

        if complete:
            return
        await asyncio.sleep(FOLLOW_INTERVAL_SECONDS)
