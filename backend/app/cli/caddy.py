import uuid
from typing import Annotated

import typer

from app.core.caddy import caddy_client
from app.services.caddy import CaddyError, CaddyService, Route
from app.utils.cli.commands import async_command
from app.utils.cli.database import database_session_factory
from app.utils.docker.names import container_name
from app.utils.domains.hostnames import ensure_hostname
from app.utils.routing.sync import sync_routes

app = typer.Typer(help="Run the Caddy service's operations.", no_args_is_help=True)


@app.command()
@async_command
async def add(
    application_id: Annotated[uuid.UUID, typer.Argument(help="The application's id.")],
    domain: Annotated[str, typer.Argument(help="The domain it answers on.")],
    port: Annotated[
        int,
        typer.Option(
            "--port",
            "-p",
            min=1,
            max=65535,
            help="The port the container's application listens on.",
        ),
    ],
) -> None:
    """Route a domain to an application's container, in place of the route the
    application had. The API's next sync, seconds later, puts back the route the
    application's record names."""
    try:
        domain = ensure_hostname(domain)
        async with caddy_client() as client:
            await CaddyService(client).add_route(Route(application_id, domain, port))
    except (ValueError, CaddyError) as error:
        typer.secho(str(error), fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error

    typer.echo(f"Domain      {domain}")
    typer.echo(f"Container   {container_name(application_id)}:{port}")


@app.command()
@async_command
async def remove(
    application_id: Annotated[uuid.UUID, typer.Argument(help="The application's id.")],
) -> None:
    """Remove an application's route."""
    try:
        async with caddy_client() as client:
            removed = await CaddyService(client).remove_route(application_id)
    except CaddyError as error:
        typer.secho(str(error), fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error

    name = container_name(application_id)
    typer.echo(f"Removed the route to {name}" if removed else f"No route to {name}")


@app.command()
@async_command
async def routes() -> None:
    """List the applications' routes."""
    try:
        async with caddy_client() as client:
            found = await CaddyService(client).list_routes()
    except CaddyError as error:
        typer.secho(str(error), fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error

    if not found:
        typer.echo("No routes")
    for route in found:
        container = container_name(route.application_id)
        typer.echo(f"{route.domain}  {container}:{route.port}")


@app.command()
@async_command
async def sync() -> None:
    """Match Caddy's routes to the database, as the API does every few seconds:
    each deployed application gets the route it went live with, and any other
    application's route is removed. A route Caddy refuses is reported, and the
    command exits with status 1."""
    try:
        async with (
            database_session_factory() as session_factory,
            caddy_client() as client,
        ):
            result = await sync_routes(session_factory, CaddyService(client))
    except CaddyError as error:
        typer.secho(str(error), fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error

    for label, changed in (("Added", result.added), ("Removed", result.removed)):
        for route in changed:
            container = container_name(route.application_id)
            typer.echo(f"{label:<8}{route.domain}  {container}:{route.port}")
    if not (result.added or result.removed or result.errors):
        typer.echo("Nothing to change")
    for problem in result.errors:
        typer.secho(problem, fg=typer.colors.RED, err=True)
    if result.errors:
        raise typer.Exit(1)
