import asyncio
import uuid
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.models.deployments import IN_PROGRESS_INDEX, DeploymentModel
from app.schemas.deployments import LogLine
from app.utils.database.constraints import violated_constraint
from app.utils.deployments.logs import read_log, remove_logs
from app.utils.deployments.transitions import TERMINAL_STATUSES
from app.utils.organizations.membership import (
    get_member_deployment,
    select_member_deployments,
)


class DeploymentInProgressError(Exception):
    """A deployment that has not finished stands in the way: of another
    deployment of its application, or of deleting it."""


class DeploymentFinishedError(Exception):
    """The deployment has finished, so it can no longer be cancelled."""


class DeploymentService:
    def __init__(self, db_session: AsyncSession) -> None:
        self.db_session = db_session

    async def create_deployment(self, application_id: uuid.UUID) -> DeploymentModel:
        """Records a new deployment of an application, pending until a pipeline
        runs it. The caller has checked that the application exists and may be
        deployed by whoever asks.

        Raises DeploymentInProgressError while another deployment of the
        application has not finished. IN_PROGRESS_INDEX decides rather than a
        lookup beforehand, so of two simultaneous requests, one fails."""
        new_deployment = DeploymentModel(application_id=application_id)
        self.db_session.add(new_deployment)
        try:
            await self.db_session.commit()
        except IntegrityError as error:
            if violated_constraint(error) != IN_PROGRESS_INDEX:
                raise
            await self.db_session.rollback()
            raise DeploymentInProgressError(
                f"Application {application_id} has a deployment in progress"
            ) from error
        await self.db_session.refresh(new_deployment)
        return new_deployment

    async def get_deployment(self, user_id: int, id: uuid.UUID) -> DeploymentModel:
        return await get_member_deployment(self.db_session, user_id, id)

    async def get_all_deployments(self, user_id: int) -> Sequence[DeploymentModel]:
        result = await self.db_session.execute(select_member_deployments(user_id))
        return result.scalars().all()

    async def read_log(
        self, deployment: DeploymentModel, offset: int
    ) -> tuple[list[LogLine], int]:
        """The lines of a deployment's log after `offset` bytes, and the offset
        the next read starts from. Raises InvalidLogOffsetError for an offset in
        the middle of a line."""
        if deployment.log_uri is None:
            return [], offset
        # Off the event loop: a whole log is up to DEPLOYMENT_LOG_MAX_BYTES
        return await asyncio.to_thread(read_log, Path(deployment.log_uri), offset)

    async def cancel_deployment(self, deployment: DeploymentModel) -> None:
        """Asks the pipeline running a deployment that has not finished to stop,
        by recording when the cancel was requested; a request already recorded
        stands. The pipeline, wherever it runs, then stops, cleans up after the
        deployment and records it `cancelled`; until then, the deployment holds
        its application. Raises DeploymentFinishedError for a deployment that has
        finished, including one that finishes meanwhile."""
        deployment_id = deployment.id
        while deployment.status not in TERMINAL_STATUSES:
            if deployment.cancel_requested_at is not None:
                return
            deployment.cancel_requested_at = func.now()
            try:
                await self.db_session.commit()
            except StaleDataError:
                # The pipeline moved the deployment on meanwhile: read it again.
                # Only a finished deployment is deleted.
                await self.db_session.rollback()
                if (
                    await self.db_session.get(
                        DeploymentModel, deployment_id, populate_existing=True
                    )
                    is None
                ):
                    break
            else:
                await self.db_session.refresh(deployment)
                return
        raise DeploymentFinishedError(
            f"Deployment {deployment_id} has already finished"
        )

    async def delete_deployment(self, deployment: DeploymentModel) -> None:
        """Deletes a finished deployment's record, then its log file. Raises
        DeploymentInProgressError for one that has not finished, which is
        cancelled first."""
        if deployment.status not in TERMINAL_STATUSES:
            raise DeploymentInProgressError(
                f"Deployment {deployment.id} is in progress"
            )
        await self.db_session.delete(deployment)
        await self.db_session.commit()
        remove_logs([deployment.log_uri])
