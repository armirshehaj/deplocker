import asyncio
import logging
import uuid
from functools import partial
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.applications import AppStatus
from app.schemas.deployments import DeploymentStatus
from app.services.docker import DockerError, DockerService, ResourceLimits
from app.services.git import GitError, GitService
from app.utils.deployments.cancellation import (
    StopRequestedError,
    cancel_when,
    run_to_completion,
    stop_requested,
)
from app.utils.deployments.logs import DeploymentLogWriter, log_path, log_size
from app.utils.deployments.transitions import TERMINAL_STATUSES
from app.utils.deployments.workspace import deployment_workspace
from app.utils.docker.names import image_tag

logger = logging.getLogger(__name__)

# The reason recorded for a deployment that an error outside the Git and Docker
# services stopped, whose details are logged
UNEXPECTED_FAILURE = "The deployment failed unexpectedly."
# The reason recorded for a deployment cut short before it finished, by the API
# stopping or the command running it being interrupted
INTERRUPTED = "The deployment was interrupted before it finished; deploy again."
# The reason recorded for a deployment stopped by a cancel
CANCELLED = "The deployment was cancelled."
# How often a running deployment reads its record, to stop once a cancel is
# requested
WATCH_INTERVAL_SECONDS = 1.0


class DeploymentPipeline:
    """Takes a deployment from its application's repository to a container that
    serves it, through the phases of the deployment state machine.

    The pipeline opens its own database session from `session_factory`, so it
    needs only a deployment's id, wherever it runs."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        git: GitService,
        docker: DockerService,
        watch_interval: float = WATCH_INTERVAL_SECONDS,
    ) -> None:
        """`session_factory` must keep objects loaded through a commit
        (`expire_on_commit=False`), as `async_session` does: the pipeline reads the
        deployment and application it loaded across the commits of its
        phases."""
        self.session_factory = session_factory
        self.git = git
        self.docker = docker
        self.watch_interval = watch_interval

    async def execute(self, deployment_id: uuid.UUID) -> None:
        """Runs a pending deployment to success. Each phase's status is committed
        as the phase starts, so a reader of the record sees the deployment's
        progress. The success also records the application `running`, with its
        new container and image.

        A deployment that fails records `failed`, with the reason as its
        `error_message`: the Git or Docker service's own message, or
        UNEXPECTED_FAILURE for any other error, which is logged. One whose task
        is cancelled records INTERRUPTED, and the cancellation goes on to the
        caller. One whose cancel is requested notices at its next status, or
        within `watch_interval` seconds while it works, and records
        `cancelled`. In every case the workspace is removed,
        and so is the container the deployment started, if any, before the record
        is finished. A deployment stopped before the deploying phase leaves the
        application and its running container as they were; a later one, once
        the deployment has begun replacing the container, records the
        application `failed` without one. A record another writer finished or
        deleted meanwhile is left as it is."""
        async with self.session_factory() as session:
            # The application whose container the deployment has begun
            # replacing: from then on, the container is this deployment's own
            replacing: uuid.UUID | None = None
            # The container the deployment started, which its record may not hold
            # yet
            started: str | None = None
            # The reason recorded if the deployment fails
            failure = UNEXPECTED_FAILURE
            succeeded = False
            try:
                deployment = await session.get_one(DeploymentModel, deployment_id)
                application = await session.get_one(
                    ApplicationModel, deployment.application_id
                )
                async with cancel_when(
                    partial(self._stop_requested, deployment_id), self.watch_interval
                ):
                    await self._advance(session, deployment, DeploymentStatus.CLONING)
                    async with deployment_workspace() as workspace:
                        repository = await self.git.clone_repository(
                            application.git_url,
                            application.branch,
                            workspace / "repository",
                        )
                        commit = await self.git.read_head_commit(repository)
                        dockerfile = self.git.resolve_dockerfile(
                            repository, application.dockerfile_path
                        )

                        tag = image_tag(application.id, commit.hash)
                        deployment.commit_hash = commit.hash
                        deployment.commit_subject = commit.subject
                        deployment.image_tag = tag
                        deployment.log_uri = str(log_path(deployment.id))
                        await self._advance(
                            session, deployment, DeploymentStatus.BUILDING
                        )
                        with DeploymentLogWriter(Path(deployment.log_uri)) as log:
                            await self.docker.build_image(
                                repository, dockerfile, tag, on_output=log.append
                            )

                    deployment.log_size = log.size
                    await self._advance(session, deployment, DeploymentStatus.DEPLOYING)
                    # The new container takes the name of the one it replaces, so
                    # the application is down from here until the new one serves
                    replacing = application.id
                    await self.docker.remove_container(application.id)
                    container = await self.docker.run_container(
                        application.id,
                        tag,
                        application.env_vars,
                        ResourceLimits(
                            memory_mb=application.memory_limit_mb,
                            cpus=application.cpu_limit,
                        ),
                    )
                    started = deployment.container_id = container.id
                    await self._advance(
                        session, deployment, DeploymentStatus.HEALTH_CHECKING
                    )
                    await self.docker.wait_until_serving(
                        application.id, application.port
                    )

                deployment.completed_at = func.now()
                # The application's running container, recorded in the
                # transaction that records the success
                application.status = AppStatus.RUNNING
                application.container_id = container.id
                application.image_tag = tag
                application.last_deployed_at = func.now()
                await self._advance(session, deployment, DeploymentStatus.SUCCESS)
                succeeded = True
            except asyncio.CancelledError:
                failure = INTERRUPTED
                raise
            except (StopRequestedError, StaleDataError):
                # A cancel was requested, or another writer finished or deleted
                # the record
                logger.info("Deployment %s was stopped", deployment_id)
            except (GitError, DockerError) as error:
                failure = str(error)
            except Exception:
                logger.exception("Deployment %s failed", deployment_id)
            finally:
                if not succeeded:
                    await self._finish(
                        session, deployment_id, failure, replacing, started
                    )

    async def finish_interrupted_deployments(self) -> int:
        """Finishes every deployment that has not finished, as a failure does:
        `cancelled` if a cancel was requested, otherwise `failed` with
        INTERRUPTED, removing the container of each that reached the deploying
        phase. Run as the API starts, before any deployment: a deployment
        unfinished then was cut short by an API that stopped without finishing
        it, or is being run by `deplocker deployments run`. Each record is
        handled on its own, and an error with one is logged. Returns how many it
        finished."""
        async with self.session_factory() as session:
            unfinished = (
                await session.execute(
                    select(
                        DeploymentModel.id,
                        DeploymentModel.status,
                        DeploymentModel.application_id,
                    ).where(DeploymentModel.status.not_in(TERMINAL_STATUSES))
                )
            ).all()
            finished = 0
            for deployment_id, status, application_id in unfinished:
                replacing = status in (
                    DeploymentStatus.DEPLOYING,
                    DeploymentStatus.HEALTH_CHECKING,
                )
                if await self._finish(
                    session,
                    deployment_id,
                    INTERRUPTED,
                    application_id if replacing else None,
                ):
                    finished += 1
            return finished

    async def _stop_requested(self, deployment_id: uuid.UUID) -> bool:
        async with self.session_factory() as session:
            return await stop_requested(session, deployment_id)

    @staticmethod
    async def _advance(
        session: AsyncSession, deployment: DeploymentModel, status: DeploymentStatus
    ) -> None:
        """Commits a deployment's next status, with every change pending in the
        session, unless its record asks it to stop, which raises
        StopRequestedError. The row stays locked from that check to the commit,
        so a cancel requested meanwhile waits, then finds the status changed. The
        commit runs to its end through a cancellation."""
        if await stop_requested(session, deployment.id, lock=True):
            raise StopRequestedError(f"Deployment {deployment.id} was asked to stop")
        deployment.status = status
        await run_to_completion(session.commit())

    async def _finish(
        self,
        session: AsyncSession,
        deployment_id: uuid.UUID,
        reason: str,
        replacing: uuid.UUID | None,
        started: str | None = None,
    ) -> bool:
        """Finishes a deployment that did not succeed, and returns whether it did:
        `cancelled` with CANCELLED if a cancel was requested by then, otherwise
        `failed` for `reason`. One that was `replacing` an application's
        container first removes it, then records the application `failed`, in the
        transaction that finishes the deployment: without a container, or with
        the one that remains when the removal fails, the one it `started` if
        any.

        A record another writer finished or deleted meanwhile is left as it is,
        but the container still goes and the application still records the
        failure; only a deployment whose success reached the database keeps
        them. The record is finished last, so a process stopped in between leaves
        it unfinished, for finish_interrupted_deployments. The work runs to its
        end through a cancellation. An error is logged rather than raised, since
        the deployment's own error is the one to report."""
        return await run_to_completion(
            self._finish_now(session, deployment_id, reason, replacing, started)
        )

    async def _finish_now(
        self,
        session: AsyncSession,
        deployment_id: uuid.UUID,
        reason: str,
        replacing: uuid.UUID | None,
        started: str | None,
    ) -> bool:
        try:
            while True:
                try:
                    return await self._try_finish(
                        session, deployment_id, reason, replacing, started
                    )
                except StaleDataError:
                    # Another writer changed the record meanwhile: read it again
                    continue
        except Exception:
            logger.exception("Deployment %s: its end was not recorded", deployment_id)
            return False

    async def _try_finish(
        self,
        session: AsyncSession,
        deployment_id: uuid.UUID,
        reason: str,
        replacing: uuid.UUID | None,
        started: str | None,
    ) -> bool:
        # The error may have left the session's transaction unusable, and the
        # record may have changed: start again from the database
        await session.rollback()
        deployment = await session.get(
            DeploymentModel, deployment_id, populate_existing=True
        )
        if deployment is not None and deployment.status == DeploymentStatus.SUCCESS:
            return False
        if deployment is not None and started is None:
            started = deployment.container_id
        if replacing is not None:
            application = await session.get(
                ApplicationModel, replacing, populate_existing=True
            )
            removed = await self._remove_container(replacing)
            if application is not None:
                application.status = AppStatus.FAILED
                if removed:
                    application.container_id = None
                    application.image_tag = None
                elif started is not None:
                    # The container the deployment started remains; otherwise
                    # the previous one does, as the application records
                    application.container_id = started
                    application.image_tag = (
                        deployment.image_tag if deployment is not None else None
                    )
        if deployment is None or deployment.status in TERMINAL_STATUSES:
            await session.commit()
            return False
        # Read after the removal, which may take a while, so that a cancel
        # requested meanwhile counts; the row stays locked until the commit, so
        # one requested later finds the deployment finished
        cancel_requested_at = await session.scalar(
            select(DeploymentModel.cancel_requested_at)
            .where(DeploymentModel.id == deployment_id)
            .with_for_update()
        )
        if cancel_requested_at is not None:
            self._mark_finished(deployment, DeploymentStatus.CANCELLED, CANCELLED)
        else:
            self._mark_finished(deployment, DeploymentStatus.FAILED, reason)
        await session.commit()
        return True

    @staticmethod
    def _mark_finished(
        deployment: DeploymentModel, status: DeploymentStatus, reason: str
    ) -> None:
        deployment.status = status
        deployment.error_message = reason
        deployment.completed_at = func.now()
        deployment.log_size = log_size(deployment.log_uri)

    async def _remove_container(self, application_id: uuid.UUID) -> bool:
        """Removes the container a deployment that did not succeed started, and
        returns whether it is gone. A Docker error is logged, so that the
        deployment is still finished."""
        try:
            await self.docker.remove_container(application_id)
        except DockerError:
            logger.exception(
                "The container of application %s was not removed", application_id
            )
            return False
        return True
