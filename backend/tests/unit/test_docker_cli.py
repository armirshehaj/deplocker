import uuid
from pathlib import Path

import anyio
import pytest
from typer.testing import CliRunner

from app.cli import app
from app.services.docker import ResourceLimits
from app.utils.docker.names import ContainerRole
from tests.deployment_fakes import FakeDockerService


@pytest.mark.usefixtures("unreachable_daemon")
@pytest.mark.parametrize(
    "command",
    [
        ["version"],
        ["network"],
        ["run", "busybox:1.36"],
        ["run", "busybox:1.36", "--next"],
        ["stop", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
        ["remove", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
        ["status", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
        ["logs", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
        ["stats", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
        ["probe", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e", "--port", "8000"],
        ["probe", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e", "--port", "8000", "--next"],
        ["switch", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"],
    ],
)
def test_command_without_a_daemon(command: list[str]) -> None:
    result = CliRunner().invoke(app, ["docker", *command])

    assert result.exit_code == 1
    assert "Docker daemon is unreachable" in result.stderr


@pytest.mark.usefixtures("unreachable_daemon")
def test_probe_of_the_next_version(monkeypatch: pytest.MonkeyPatch) -> None:
    application_id = uuid.uuid4()
    docker = FakeDockerService()
    anyio.run(
        docker.run_container,
        application_id,
        "busybox:1.36",
        {},
        ResourceLimits(memory_mb=64, cpus=0.5),
        ContainerRole.NEXT,
    )
    monkeypatch.setattr("app.cli.docker.DockerService", lambda client, **_: docker)

    result = CliRunner().invoke(
        app, ["docker", "probe", str(application_id), "--port", "8000", "--next"]
    )

    assert result.exit_code == 0
    assert result.stdout == (
        f"deplocker-app-{application_id}-next accepts connections on port 8000\n"
    )


@pytest.mark.usefixtures("unreachable_daemon")
def test_build_without_a_daemon(tmp_path: Path) -> None:
    (tmp_path / "Dockerfile").write_text("FROM busybox:1.36\n")

    result = CliRunner().invoke(
        app, ["docker", "build", str(tmp_path), "--tag", "deplocker-unbuilt"]
    )

    assert result.exit_code == 1
    assert "Build failed" in result.stderr


def test_image_tag() -> None:
    application_id = "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e"
    commit_hash = "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"

    result = CliRunner().invoke(
        app, ["docker", "image-tag", application_id, commit_hash]
    )

    assert result.exit_code == 0
    assert result.stdout == f"deplocker-app-{application_id}:{commit_hash}\n"


def test_image_tag_of_a_branch_name() -> None:
    result = CliRunner().invoke(
        app, ["docker", "image-tag", "0b3e9c4e-5f1a-4c2b-9d7e-8a6f5b4c3d2e", "main"]
    )

    assert result.exit_code == 1
    assert "Not a full commit hash" in result.stderr


def test_run_with_a_malformed_variable() -> None:
    result = CliRunner().invoke(
        app, ["docker", "run", "busybox:1.36", "-e", "GREETING"]
    )

    assert result.exit_code == 1
    assert "Not NAME=VALUE: GREETING" in result.stderr
