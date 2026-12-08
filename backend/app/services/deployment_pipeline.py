import asyncio
import logging
import uuid
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.docker import DockerError, DockerService, ResourceLimits
from app.services.git import GitError, GitService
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
    ) -> None:
        """`session_factory` must keep objects loaded through a commit
        (`expire_on_commit=False`), as `async_session` does: the pipeline reads the
        deployment and application it loaded across the commits of its
        phases."""
        self.session_factory = session_factory
        self.git = git
        self.docker = docker

    async def execute(self, deployment_id: uuid.UUID) -> None:
        """Runs a pending deployment to success. Each phase's status is committed
        as the phase starts, so a reader of the record sees the deployment's
        progress.

        A deployment that fails records `failed`, with the reason as its
        `error_message`: the Git or Docker service's own message, or
        UNEXPECTED_FAILURE for any other error, which is logged. One that is
        cancelled records INTERRUPTED, and the cancellation goes on to the
        caller. Either way, the workspace is removed, and so is the container the
        deployment started, if any; a failure before the deploying phase leaves
        the application's running container as it was. A record another writer
        finished or deleted meanwhile is left as it is."""
        async with self.session_factory() as session:
            deployment = await session.get_one(DeploymentModel, deployment_id)
            application = await session.get_one(
                ApplicationModel, deployment.application_id
            )
            # Whether the application's previous container has been removed: from
            # then on, its container is this deployment's own
            replaced = False
            failure: str | None = None
            try:
                deployment.status = DeploymentStatus.CLONING
                await session.commit()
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
                    deployment.status = DeploymentStatus.BUILDING
                    deployment.commit_hash = commit.hash
                    deployment.commit_subject = commit.subject
                    deployment.image_tag = tag
                    deployment.log_uri = str(log_path(deployment.id))
                    await session.commit()
                    with DeploymentLogWriter(Path(deployment.log_uri)) as log:
                        await self.docker.build_image(
                            repository, dockerfile, tag, on_output=log.append
                        )

                deployment.status = DeploymentStatus.DEPLOYING
                deployment.log_size = log.size
                await session.commit()
                # The new container takes the name of the one it replaces, so the
                # application is down from here until the new one serves
                await self.docker.remove_container(application.id)
                replaced = True
                container = await self.docker.run_container(
                    application.id,
                    tag,
                    application.env_vars,
                    ResourceLimits(
                        memory_mb=application.memory_limit_mb,
                        cpus=application.cpu_limit,
                    ),
                )
                deployment.container_id = container.id

                deployment.status = DeploymentStatus.HEALTH_CHECKING
                await session.commit()
                await self.docker.wait_until_serving(application.id, application.port)

                deployment.status = DeploymentStatus.SUCCESS
                deployment.completed_at = func.now()
                await session.commit()
            except asyncio.CancelledError:
                failure = INTERRUPTED
                raise
            except StaleDataError:
                # Another writer finished or deleted the record meanwhile
                logger.info("Deployment %s was ended elsewhere", deployment_id)
            except (GitError, DockerError) as error:
                failure = str(error)
            except Exception:
                logger.exception("Deployment %s failed", deployment_id)
                failure = UNEXPECTED_FAILURE
            finally:
                if failure is not None:
                    await self._record_failure(
                        session, deployment_id, failure, remove_container=replaced
                    )

    async def fail_interrupted_deployments(self) -> int:
        """Records INTERRUPTED on every deployment that has not finished, as a
        failure does, removing the container of each that reached the deploying
        phase. Run as the API starts, before any deployment: a deployment
        unfinished then was cut short by an API that stopped without finishing
        it, or is being run by `deplocker deployments run`. Each record is
        handled on its own, and an error with one is logged. Returns how many it
        failed."""
        async with self.session_factory() as session:
            unfinished = (
                await session.execute(
                    select(DeploymentModel.id, DeploymentModel.status).where(
                        DeploymentModel.status.not_in(TERMINAL_STATUSES)
                    )
                )
            ).all()
            failed = 0
            for deployment_id, status in unfinished:
                if await self._record_failure(
                    session,
                    deployment_id,
                    INTERRUPTED,
                    remove_container=status
                    in (DeploymentStatus.DEPLOYING, DeploymentStatus.HEALTH_CHECKING),
                ):
                    failed += 1
            return failed

    async def _record_failure(
        self,
        session: AsyncSession,
        deployment_id: uuid.UUID,
        reason: str,
        remove_container: bool,
    ) -> bool:
        """Records a deployment as failed for `reason`, first removing its
        application's container if `remove_container`, and returns whether it
        did. A record another writer finished or deleted meanwhile is left as it
        is, and so is the container.

        The record is finished last, so a process stopped in between leaves it
        unfinished, for fail_interrupted_deployments. An error is logged rather
        than raised, since the deployment's own error is the one to report."""
        try:
            # The error may have left the session's transaction unusable, and the
            # record may have changed: start again from the database
            await session.rollback()
            deployment = await session.get(
                DeploymentModel, deployment_id, populate_existing=True
            )
            if deployment is None or deployment.status in TERMINAL_STATUSES:
                return False
            if remove_container:
                await self._remove_container(deployment.application_id)
            self._mark_failed(deployment, reason)
            await session.commit()
            return True
        except Exception:
            logger.exception(
                "Deployment %s: its failure was not recorded", deployment_id
            )
            return False

    @staticmethod
    def _mark_failed(deployment: DeploymentModel, reason: str) -> None:
        deployment.status = DeploymentStatus.FAILED
        deployment.error_message = reason
        deployment.completed_at = func.now()
        deployment.log_size = log_size(deployment.log_uri)

    async def _remove_container(self, application_id: uuid.UUID) -> None:
        """Removes the container a failed deployment started. A Docker error is
        logged, so that the failure is still recorded."""
        try:
            await self.docker.remove_container(application_id)
        except DockerError:
            logger.exception(
                "The container of application %s was not removed", application_id
            )
