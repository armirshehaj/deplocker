from typing import Annotated

import typer
from fastapi import HTTPException

from app.utils.auth.confirmation import (
    CONFIRMATION_WINDOW,
    ensure_awaiting_confirmation,
    generate_confirmation_token,
)
from app.utils.auth.deplocker_auth import get_user_by_identifier
from app.utils.cli.commands import async_command
from app.utils.cli.database import database_session_factory
from app.utils.email.confirmation import confirmation_url

app = typer.Typer(help="Work with the platform's accounts.", no_args_is_help=True)


@app.command()
@async_command
async def confirmation_link(
    identifier: Annotated[
        str, typer.Argument(help="The account's username or email address.")
    ],
) -> None:
    """Print the link that confirms an account, as its confirmation email carries
    it, without sending an email. Whoever opens the link confirms the account. An
    account that is confirmed, or was released unconfirmed, prints an error and
    exits with status 1."""
    async with (
        database_session_factory() as session_factory,
        session_factory() as session,
    ):
        user = await get_user_by_identifier(session, identifier)

    if user is None:
        typer.secho(f"No account uses {identifier}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    try:
        ensure_awaiting_confirmation(user)
    except HTTPException as error:
        typer.secho(error.detail, fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from error

    token = generate_confirmation_token(user.email, user.created_at)
    typer.echo(f"Link     {confirmation_url(user.email, token)}")
    typer.echo(f"Expires  {user.created_at + CONFIRMATION_WINDOW:%Y-%m-%d %H:%M}")
