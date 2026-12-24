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

# The reason recorded for a deployment that an error outside the Git, Docker
# and Caddy services stopped, whose details are logged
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
        caddy: CaddyService,
        watch_interval: float = WATCH_INTERVAL_SECONDS,
    ) -> None:
        """`session_factory` must keep objects loaded through a commit
        (`expire_on_commit=False`), as `async_session` does: the pipeline reads the
        deployment and application it loaded across the commits of its
        phases."""
        self.session_factory = session_factory
        self.git = git
        self.docker = docker
        self.caddy = caddy
        self.watch_interval = watch_interval

    async def execute(self, deployment_id: uuid.UUID) -> None:
        """Runs a pending deployment to success. Each phase's status is committed
        as the phase starts, so a reader of the record sees the deployment's
        progress. The new version starts beside the one that serves, and takes
        the application's name once it accepts connections, and the application's
        domain is routed to it, in the transaction that records the success; the
        success also records the application `running`, with its new container
        and image, and the previous version is removed after it.

        A deployment that fails records `failed`, with the reason as its
        `error_message`: the Git, Docker or Caddy service's own message, or
        UNEXPECTED_FAILURE for any other error, which is logged. One whose task
        is cancelled records INTERRUPTED, unless its switch has begun: the switch
        and the commit of the success then run to their end, and a success they
        record stands. Either way the cancellation goes on to the caller. One
        whose cancel is requested notices at its next status, or within
        `watch_interval` seconds while it works, and records `cancelled`. In
        every case the workspace is removed, and once the deploying phase has
        begun, the application's containers are restored to the one its record
        names, and its route put back as it was, before the deployment's record
        is finished. The application's record changes only with a success. A
        record another writer finished or deleted meanwhile is left as it is."""
        async with self.session_factory() as session:
            # The application whose containers the deployment has begun changing:
            # from then on, its cleanup restores them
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
                # The application's running container, recorded in the
                # transaction that records the success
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
        """Finishes every deployment that has not finished, as a failure does:
        `cancelled` if a cancel was requested, otherwise `failed` with
        INTERRUPTED, restoring the containers of the application of each that
        reached the deploying phase. Run as the API starts, before any
        deployment: a deployment unfinished then was cut short by an API that
        stopped without finishing it, or is being run by `deplocker deployments
        run`. Each record is handled on its own, and an error with one is logged.
        Returns how many it finished."""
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
        """Commits a deployment's next status, with every change pending in the
        session, unless its record asks it to stop, which raises
        StopRequestedError. The row stays locked from that check to the commit,
        so a cancel requested meanwhile waits, then finds the status changed. The
        commit runs to its end through a cancellation."""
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
        """Hands the application's name to the new version, routes the
        application's domain to its port and commits the deployment's success,
        with every change pending in the session, unless its record asks it to
        stop, which raises StopRequestedError. The row stays locked from that
        check to the commit, so a cancel requested during the switch waits, then
        finds the deployment finished. An application still routed by the domain,
        which it gave up without deploying since, loses its route."""
        if await stop_requested(session, deployment.id, lock=True):
            raise StopRequestedError(f"Deployment {deployment.id} was asked to stop")
        # The domain may have changed, and gone to another application, since the
        # deployment started; the lock keeps it as it is until the commit. The port
        # stays the one the new version was checked on
        await session.refresh(application, ["domain"], with_for_update=True)
        await self.docker.switch_to_next(application.id)
        await self.caddy.add_route(
            Route(application.id, application.domain, application.port)
        )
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
        """Finishes a deployment that did not succeed, and returns whether it did:
        `cancelled` with CANCELLED if a cancel was requested by then, otherwise
        `failed` for `reason`. One that was `replacing` an application's
        containers first restores them to the one the application's record names,
        which is the deployment's own only when its success reached the database;
        unless it did, `undo_route` then puts the application's route back.

        A record another writer finished or deleted meanwhile is left as it is,
        but the containers are still restored, so only a deployment whose success
        reached the database keeps its container. The record is finished last,
        so a process stopped in between leaves it unfinished, for
        finish_interrupted_deployments. The work runs to its end through a
        cancellation. An error is logged rather than raised, since the
        deployment's own error is the one to report."""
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
            # Whatever the deployment's status: after a success that reached the
            # database, the record names the new version, and the restore removes
            # only the previous one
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
        # Read after the restore, which may take a while, so that a cancel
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
