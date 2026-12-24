import asyncio
import logging
import uuid

from app.logging_conf.context import deployment_context
from app.services.deployment_pipeline import DeploymentPipeline

logger = logging.getLogger(__name__)


class DeploymentRunner:
    """Runs deployments in the background of the API process, so the request for
    one is answered while it runs."""

    def __init__(self, pipeline: DeploymentPipeline) -> None:
        self.pipeline = pipeline
        # asyncio keeps no task alive by itself
        self.tasks: set[asyncio.Task[None]] = set()

    def start(self, deployment_id: uuid.UUID) -> None:
        """Starts a pending deployment and returns at once. The deployment's
        record must be committed, since the pipeline reads it in a session of its
        own."""
        task = asyncio.create_task(self._run(deployment_id))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def shutdown(self) -> None:
        """Cancels every running deployment and waits until each has stopped."""
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, deployment_id: uuid.UUID) -> None:
        with deployment_context(deployment_id):
            try:
                await self.pipeline.execute(deployment_id)
            except Exception:
                # No caller awaits the task, so its error is reported here
                logger.exception("Deployment %s failed", deployment_id)
