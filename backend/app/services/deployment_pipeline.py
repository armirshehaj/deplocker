import uuid
from pathlib import Path

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentStatus
from app.services.docker import DockerService, ResourceLimits
from app.services.git import GitService
from app.utils.deployments.logs import DeploymentLogWriter, log_path
from app.utils.deployments.workspace import deployment_workspace
from app.utils.docker.names import image_tag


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
        progress. An error raised in a phase propagates, and the record stays in
        that phase."""
        async with self.session_factory() as session:
            deployment = await session.get_one(DeploymentModel, deployment_id)
            application = await session.get_one(
                ApplicationModel, deployment.application_id
            )

            deployment.status = DeploymentStatus.CLONING
            await session.commit()
            async with deployment_workspace() as workspace:
                repository = await self.git.clone_repository(
                    application.git_url, application.branch, workspace / "repository"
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
            container = await self.docker.run_container(
                application.id,
                tag,
                application.env_vars,
                ResourceLimits(
                    memory_mb=application.memory_limit_mb, cpus=application.cpu_limit
                ),
            )
            deployment.container_id = container.id

            deployment.status = DeploymentStatus.HEALTH_CHECKING
            await session.commit()
            await self.docker.wait_until_serving(application.id, application.port)

            deployment.status = DeploymentStatus.SUCCESS
            deployment.completed_at = func.now()
            await session.commit()
