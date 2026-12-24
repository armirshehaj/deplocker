from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli import app
from app.core.conf import settings


def test_add_with_a_malformed_domain() -> None:
    result = CliRunner().invoke(
        app,
        ["caddy", "add", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e", "*", "-p", "3000"],
    )

    assert result.exit_code == 1
    assert "full hostname" in result.stderr


@pytest.mark.parametrize(
    "command",
    [
        [
            "add",
            "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e",
            "shop.deplocker.com",
            "--port",
            "3000",
        ],
        ["remove", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
        ["routes"],
        ["sync"],
    ],
)
def test_command_without_caddy(
    command: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(settings, "CADDY_ADMIN_SOCKET", tmp_path / "admin.sock")

    result = CliRunner().invoke(app, ["caddy", *command])

    assert result.exit_code == 1
    assert "Caddy's admin API is unreachable" in result.stderr
