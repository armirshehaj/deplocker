import asyncio
import time
import uuid
from typing import Annotated

import typer

from app.core.caddy import caddy_client
from app.core.docker import docker_client
from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.deployments import DeploymentStatus, LogLine
from app.services.caddy import CaddyService
from app.services.deployment import (
    DeploymentFinishedError,
    DeploymentInProgressError,
    DeploymentService,
)
from app.services.deployment_pipeline import DeploymentPipeline
from app.services.docker import DockerError, DockerService
from app.services.git import GitService
from app.utils.cli.commands import async_command
from app.utils.cli.database import database_session_factory
from app.utils.deployments.in_progress import deployment_in_progress
from app.utils.deployments.logs import InvalidLogOffsetError
from app.utils.deployments.progress import follow_deployment, follow_log
from app.utils.docker.names import container_name

app = typer.Typer(
    help="Run the deployment pipeline and read deployments' records.",
    no_args_is_help=True,
)


@app.command()
@async_command
async def run(
    application_id: Annotated[uuid.UUID, typer.Argument(help="The application's id.")],
) -> None:
    """Deploy an application as the platform does, from a clone of its branch to
    a container that serves it on its domain. Each new status, and each line of the build's
    output, shows as a client polling the deployment sees it. A deployment that
    does not succeed prints its error and exits with status 1."""
    async with database_session_factory() as session_factory:
        async with session_factory() as session:
            if await session.get(ApplicationModel, application_id) is None:
                typer.secho(
                    f"No application {application_id}", fg=typer.colors.RED, err=True
                )
                raise typer.Exit(1)
            try:
                deployment = await DeploymentService(session).create_deployment(
                    application_id
                )
            except DeploymentInProgressError as error:
                typer.secho(str(error), fg=typer.colors.RED, err=True)
                raise typer.Exit(1) from error

        started = time.perf_counter()
        async with docker_client() as client, caddy_client() as caddy:
            pipeline = DeploymentPipeline(
                session_factory,
                GitService(),
                DockerService(client),
                CaddyService(caddy),
            )
            execution = asyncio.create_task(pipeline.execute(deployment.id))
            try:
                async for event in follow_deployment(
                    session_factory, deployment.id, execution
                ):
                    if isinstance(event, LogLine):
                        typer.echo(f"  {event.line}")
                    else:
                        typer.echo(event)
            finally:
                if not execution.done():
                    # The command was interrupted: the deployment stops and
                    # records why, unless its switch has begun, which then runs
                    # to its end with the commit of the success
                    execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
            await execution
        elapsed = time.perf_counter() - started

        async with session_factory() as session:
            deployment = await session.get_one(DeploymentModel, deployment.id)
            application = await session.get_one(ApplicationModel, application_id)

    typer.echo()
    typer.echo(f"Deployment  {deployment.id}")
    typer.echo(f"Status      {deployment.status}")
    # What the deployment reached before it ended
    if deployment.commit_hash is not None:
        typer.echo(f"Commit      {deployment.commit_hash}")
    if deployment.image_tag is not None:
        typer.echo(f"Image       {deployment.image_tag}")
    if deployment.container_id is not None:
        typer.echo(f"Container   {deployment.container_id}")
    typer.echo(f"Application {application.status.value}")
    if deployment.status == DeploymentStatus.SUCCESS:
        typer.echo(f"Domain      {application.domain}")
    typer.echo(f"Took        {elapsed:.1f}s")
    if deployment.status != DeploymentStatus.SUCCESS:
        typer.secho(
            deployment.error_message or "The deployment did not succeed",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)


@app.command()
@async_command
async def show(
    deployment_id: Annotated[uuid.UUID, typer.Argument(help="The deployment's id.")],
) -> None:
    """Show a deployment's record."""
    async with (
        database_session_factory() as session_factory,
        session_factory() as session,
    ):
        deployment = await session.get(DeploymentModel, deployment_id)
    if deployment is None:
        typer.secho(f"No deployment {deployment_id}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)

    typer.echo(f"Deployment  {deployment.id}")
    typer.echo(f"Application {deployment.application_id}")
    typer.echo(f"Status      {deployment.status}")
    typer.echo(f"Started     {deployment.started_at:%Y-%m-%d %H:%M:%S}")
    if deployment.completed_at is not None:
        typer.echo(f"Completed   {deployment.completed_at:%Y-%m-%d %H:%M:%S}")
    if deployment.cancel_requested_at is not None:
        typer.echo(
            f"Cancel      requested {deployment.cancel_requested_at:%Y-%m-%d %H:%M:%S}"
        )
    if deployment.commit_hash is not None:
        typer.echo(f"Commit      {deployment.commit_hash}")
        typer.echo(f"Subject     {deployment.commit_subject}")
    if deployment.image_tag is not None:
        typer.echo(f"Image       {deployment.image_tag}")
    if deployment.container_id is not None:
        typer.echo(f"Container   {deployment.container_id}")
    if deployment.error_message is not None:
        typer.echo(f"Error       {deployment.error_message}")


@app.command()
@async_command
async def cancel(
    deployment_id: Annotated[uuid.UUID, typer.Argument(help="The deployment's id.")],
) -> None:
    """Cancel a deployment in progress, as a client does: the pipeline running
    it, in the API or in `deplocker deployments run`, notices within a second,
    cleans up and records it cancelled. A deployment that has finished prints
    the error and exits with status 1."""
    async with (
        database_session_factory() as session_factory,
        session_factory() as session,
    ):
        deployment = await session.get(DeploymentModel, deployment_id)
        if deployment is None:
            typer.secho(f"No deployment {deployment_id}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        try:
            await DeploymentService(session).cancel_deployment(deployment)
        except DeploymentFinishedError as error:
            typer.secho(str(error), fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from error

    typer.echo(f"Deployment  {deployment.id}")
    typer.echo(f"Status      {deployment.status}")
    typer.echo(
        f"Cancel      requested {deployment.cancel_requested_at:%Y-%m-%d %H:%M:%S}"
    )


@app.command()
@async_command
async def restore(
    application_id: Annotated[uuid.UUID, typer.Argument(help="The application's id.")],
) -> None:
    """Restore an application's containers to the one its record names: the
    previous version takes the application's name back unless that container
    holds it, then the next and previous versions are removed. Refuses while a
    deployment of the application is in progress."""
    # The application's row stays locked until the session closes, after the
    # restore, so a deployment requested meanwhile waits for it
    async with (
        database_session_factory() as session_factory,
        session_factory() as session,
    ):
        application = await session.get(
            ApplicationModel, application_id, with_for_update=True
        )
        if application is None:
            typer.secho(
                f"No application {application_id}", fg=typer.colors.RED, err=True
            )
            raise typer.Exit(1)
        if await deployment_in_progress(session, ApplicationModel.id == application.id):
            typer.secho(
                f"Application {application.id} has a deployment in progress",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(1)
        try:
            async with docker_client() as client:
                holder = await DockerService(client).restore_containers(
                    application.id, application.container_id
                )
        except DockerError as error:
            typer.secho(str(error), fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from error

    name = container_name(application.id)
    if holder is None:
        typer.echo(f"No container {name}")
    else:
        typer.echo(f"Container   {name}")
        typer.echo(f"ID          {holder}")


@app.command()
@async_command
async def logs(
    deployment_id: Annotated[uuid.UUID, typer.Argument(help="The deployment's id.")],
    offset: Annotated[
        int,
        typer.Option(
            min=0,
            help="Start after this many bytes of the log: the next offset a "
            "previous call printed.",
        ),
    ] = 0,
    follow: Annotated[
        bool,
        typer.Option(
            "--follow",
            "-f",
            help="Go on printing the lines as the build writes them, until the "
            "deployment has finished.",
        ),
    ] = False,
) -> None:
    """Print a deployment's log after an offset, as a client reading it gets it,
    then the offset the next read starts from."""
    async with (
        database_session_factory() as session_factory,
        session_factory() as session,
    ):
        deployment = await session.get(DeploymentModel, deployment_id)
        if deployment is None:
            typer.secho(f"No deployment {deployment_id}", fg=typer.colors.RED, err=True)
            raise typer.Exit(1)
        try:
            async for read in follow_log(session, deployment_id, offset):
                for line in read.lines:
                    logged_at = line.logged_at.time().isoformat(timespec="milliseconds")
                    typer.echo(f"{logged_at}  {line.line}")
                offset = read.next_offset
                if not follow:
                    break
        except InvalidLogOffsetError as error:
            typer.secho(str(error), fg=typer.colors.RED, err=True)
            raise typer.Exit(1) from error

    typer.echo()
    typer.echo(f"Next offset {offset}")
