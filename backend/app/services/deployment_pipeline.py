import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from app.logging_conf.context import deployment_context
from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.applications import AppStatus
from app.schemas.deployments import DeploymentStatus
from app.services.caddy import CaddyError, CaddyService, Route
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
from app.utils.docker.names import ContainerRole, image_tag
from app.utils.routing.caddy import remove_routes

logger = logging.getLogger(__name__)

# The reasons recorded for a deployment that did not succeed, when no service's
# error gives one
UNEXPECTED_FAILURE = "The deployment failed unexpectedly."
INTERRUPTED = "The deployment was interrupted before it finished; deploy again."
CANCELLED = "The deployment was cancelled."
# How often a running deployment checks whether a cancel was requested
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
        caddy: CaddyService,
        watch_interval: float = WATCH_INTERVAL_SECONDS,
    ) -> None:
        """`session_factory` must keep objects loaded through a commit
        (`expire_on_commit=False`): the pipeline reads them across its phases."""
        self.session_factory = session_factory
        self.git = git
        self.docker = docker
        self.caddy = caddy
        self.watch_interval = watch_interval

    async def execute(self, deployment_id: uuid.UUID) -> None:
        """Runs a pending deployment to its end and records the outcome: `success`,
        `failed` with the reason, or `cancelled`.

        The version that serves keeps serving until the new one accepts
        connections. A deployment that does not succeed leaves the application
        with the record, container and route it had. One whose task is cancelled
        fails as INTERRUPTED, unless the switch to the new version has begun,
        which then runs to its end."""
        async with self.session_factory() as session:
            # The application whose containers the cleanup must restore
            replacing: uuid.UUID | None = None
            # Puts back the route the application had before the deployment
            undo_route: Callable[[], Awaitable[None]] | None = None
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
                    replacing = application.id
                    undo_route = partial(
                        self._restore_route,
                        application.id,
                        await self.caddy.find_route(application.id),
                    )
                    # Clears what an earlier deployment cut short left behind
                    await self.docker.restore_containers(
                        application.id, application.container_id
                    )
                    container = await self.docker.run_container(
                        application.id,
                        tag,
                        application.env_vars,
                        ResourceLimits(
                            memory_mb=application.memory_limit_mb,
                            cpus=application.cpu_limit,
                        ),
                        ContainerRole.NEXT,
                    )
                    deployment.container_id = container.id
                    await self._advance(
                        session, deployment, DeploymentStatus.HEALTH_CHECKING
                    )
                    await self.docker.wait_until_serving(
                        application.id, application.port, ContainerRole.NEXT
                    )

                deployment.completed_at = func.now()
                # Committed together with the success
                application.status = AppStatus.RUNNING
                application.container_id = container.id
                application.image_tag = tag
                application.last_deployed_at = func.now()
                await run_to_completion(self._go_live(session, deployment, application))
                succeeded = True
                await run_to_completion(self._restore(application.id, container.id))
            except asyncio.CancelledError:
                failure = INTERRUPTED
                raise
            except (StopRequestedError, StaleDataError):
                # A cancel was requested, or another writer finished or deleted
                # the record
                logger.info("Deployment %s was stopped", deployment_id)
            except (GitError, DockerError, CaddyError) as error:
                failure = str(error)
            except Exception:
                logger.exception("Deployment %s failed", deployment_id)
            finally:
                if not succeeded:
                    await self._finish(
                        session, deployment_id, failure, replacing, undo_route
                    )

    async def finish_interrupted_deployments(self) -> int:
        """Finishes the deployments that an API which stopped left unfinished, and
        restores their applications' containers. Returns how many it finished.

        Run it before any deployment starts: it takes every unfinished one for
        interrupted, even one `deplocker deployments run` is running."""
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
                with deployment_context(deployment_id):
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
        """Commits a deployment's next status and the session's other changes, or
        raises StopRequestedError if its record asks it to stop. The row stays
        locked in between, so a later cancel waits, then finds the new status."""
        if await stop_requested(session, deployment.id, lock=True):
            raise StopRequestedError(f"Deployment {deployment.id} was asked to stop")
        deployment.status = status
        await run_to_completion(session.commit())

    async def _go_live(
        self,
        session: AsyncSession,
        deployment: DeploymentModel,
        application: ApplicationModel,
    ) -> None:
        """Switches the application's name and domain to the new version and commits
        the success, or raises StopRequestedError if the deployment's record asks
        it to stop. The row stays locked in between, so a later cancel waits, then
        finds the deployment finished."""
        if await stop_requested(session, deployment.id, lock=True):
            raise StopRequestedError(f"Deployment {deployment.id} was asked to stop")
        # The domain may have changed since the deployment started, and is locked
        # until the commit; the port stays the one the health check reached
        await session.refresh(application, ["domain"], with_for_update=True)
        await self.docker.switch_to_next(application.id)
        await self.caddy.add_route(
            Route(application.id, application.domain, application.port)
        )
        # Applications that gave up this domain but have not deployed since
        displaced = (
            await session.scalars(
                update(ApplicationModel)
                .where(
                    ApplicationModel.routed_domain == application.domain,
                    ApplicationModel.id != application.id,
                )
                .values(routed_domain=None, routed_port=None)
                .returning(ApplicationModel.id)
            )
        ).all()
        application.routed_domain = application.domain
        application.routed_port = application.port
        deployment.status = DeploymentStatus.SUCCESS
        await session.commit()
        await remove_routes(self.caddy, displaced)

    async def _finish(
        self,
        session: AsyncSession,
        deployment_id: uuid.UUID,
        reason: str,
        replacing: uuid.UUID | None,
        undo_route: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """Records a deployment that did not succeed as `cancelled`, if a cancel was
        requested, or as `failed` for `reason`, and returns whether it did. Before
        that, it restores the containers of the application it was `replacing`,
        and the route with `undo_route`.

        The record comes last, so a process killed before then leaves it to
        finish_interrupted_deployments. An error is logged rather than raised,
        since the deployment's own error is the one to report."""
        return await run_to_completion(
            self._finish_now(session, deployment_id, reason, replacing, undo_route)
        )

    async def _finish_now(
        self,
        session: AsyncSession,
        deployment_id: uuid.UUID,
        reason: str,
        replacing: uuid.UUID | None,
        undo_route: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        try:
            while True:
                try:
                    return await self._try_finish(
                        session, deployment_id, reason, replacing, undo_route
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
        undo_route: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        # The error may have left the session's transaction unusable, and the
        # record may have changed: start again from the database
        await session.rollback()
        deployment = await session.get(
            DeploymentModel, deployment_id, populate_existing=True
        )
        if replacing is not None:
            # Safe even after a success that reached the database: the record then
            # names the new version
            application = await session.get(
                ApplicationModel, replacing, populate_existing=True
            )
            await self._restore(
                replacing, application.container_id if application else None
            )
        if undo_route is not None and (
            deployment is None or deployment.status != DeploymentStatus.SUCCESS
        ):
            await undo_route()
        if deployment is None or deployment.status in TERMINAL_STATUSES:
            return False
        # Read after the restore, so a cancel requested during it counts; the lock
        # holds off a later one until the commit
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

    async def _restore(self, application_id: uuid.UUID, recorded: str | None) -> None:
        """Restores an application's containers to the `recorded` one. A Docker
        error is logged, so that the deployment still finishes; the next
        deployment's restore tries again."""
        try:
            await self.docker.restore_containers(application_id, recorded)
        except DockerError:
            logger.exception(
                "The containers of application %s were not restored", application_id
            )

    async def _restore_route(
        self, application_id: uuid.UUID, previous: Route | None
    ) -> None:
        """Gives an application back its `previous` route, or none if it had none.
        A Caddy error is logged, so that the deployment still finishes; the next
        successful deployment sets the route again."""
        try:
            if previous is None:
                await self.caddy.remove_route(application_id)
            else:
                await self.caddy.add_route(previous)
        except CaddyError:
            logger.exception(
                "The route of application %s was not restored", application_id
            )
