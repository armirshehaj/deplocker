import asyncio
import uuid
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager
from sqlalchemy.orm.exc import StaleDataError

from app.models.applications import ApplicationModel
from app.models.deployments import IN_PROGRESS_INDEX, DeploymentModel
from app.models.projects import ProjectModel
from app.schemas.deployments import LogLine
from app.utils.database.constraints import violated_constraint
from app.utils.deployments.logs import read_log, remove_logs
from app.utils.deployments.transitions import TERMINAL_STATUSES
from app.utils.organizations.membership import get_member_deployment


class DeploymentInProgressError(Exception):
    """A deployment that has not finished stands in the way: of another
    deployment of its application, or of deleting it."""


class DeploymentFinishedError(Exception):
    """The deployment has finished, so it can no longer be cancelled."""


class DeploymentService:
    def __init__(self, db_session: AsyncSession) -> None:
        self.db_session = db_session

    async def create_deployment(self, application_id: uuid.UUID) -> DeploymentModel:
        """Records a pending deployment of an application, which the caller has
        checked exists and may be deployed by whoever asks.

        Raises DeploymentInProgressError while another has not finished.
        IN_PROGRESS_INDEX decides rather than a lookup beforehand, so of two
        simultaneous requests, one fails."""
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

    async def list_organization_deployments(
        self, organization_id: uuid.UUID
    ) -> Sequence[DeploymentModel]:
        """The deployments of an organization's applications, newest first. Of
        each one's application and project, only the id and name are loaded. The
        caller has checked that whoever asks belongs to the organization."""
        result = await self.db_session.execute(
            select(DeploymentModel)
            .join(DeploymentModel.application)
            .join(ApplicationModel.project)
            .where(ProjectModel.organization_id == organization_id)
            .order_by(DeploymentModel.started_at.desc())
            .options(
                contains_eager(DeploymentModel.application)
                .load_only(ApplicationModel.id, ApplicationModel.name)
                .contains_eager(ApplicationModel.project)
                .load_only(ProjectModel.id, ProjectModel.name)
            )
        )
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
        """Asks the pipeline running a deployment to stop; a request already
        recorded stands. The deployment holds its application until the pipeline
        has cleaned up and recorded it `cancelled`. Raises DeploymentFinishedError
        for a deployment that has finished, even meanwhile."""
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
        DeploymentInProgressError for one that has not finished."""
        if deployment.status not in TERMINAL_STATUSES:
            raise DeploymentInProgressError(
                f"Deployment {deployment.id} is in progress"
            )
        await self.db_session.delete(deployment)
        await self.db_session.commit()
        remove_logs([deployment.log_uri])
