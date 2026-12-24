"""Deployments as a client drives them, from the deploy request to a serving
container: the requests go through the API, a real runner runs the pipeline, git
clones a repository on the test's disk, and the image is built and run on the
host's Docker daemon, and served on its domain by the test stack's Caddy."""

import asyncio
import itertools
import socket
import subprocess
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable
from http import HTTPStatus
from pathlib import Path
from typing import Any

import aiodocker
import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import get_db_session
from app.main import app
from app.models import ApplicationModel, DeploymentModel
from app.services.caddy import CaddyService
from app.services.deployment_pipeline import CANCELLED, DeploymentPipeline
from app.services.deployment_runner import DeploymentRunner
from app.services.docker import DockerService, ResourceLimits
from app.services.git import GitService
from app.utils.auth.shared import get_current_session
from app.utils.deployments.runner import get_deployment_runner
from app.utils.deployments.transitions import TERMINAL_STATUSES
from app.utils.docker.names import ContainerRole, container_name
from app.utils.routing.caddy import get_caddy_service
from tests.docker_builds import docker_processes, is_step_output

pytestmark = [pytest.mark.docker, pytest.mark.caddy, pytest.mark.anyio]

# How long a test waits for a deployment: longer than its health check's 60
# seconds, so a container that never serves fails its deployment first
DEPLOYMENT_TIMEOUT_SECONDS = 120

# A build whose step fails
FAILS_TO_BUILD = "FROM busybox:1.36\nRUN exit 7\n"

# A container that exits as soon as it starts
EXITS = 'FROM busybox:1.36\nCMD ["sh", "-c", "exit 3"]\n'

# A build whose step says it sleeps, then sleeps for longer than a test waits
SLEEPS_WHILE_BUILDING = "FROM busybox:1.36\nRUN echo sleeping && sleep 300\n"

# How often a test asks the application for its page
POLL_INTERVAL_SECONDS = 0.05

# What a poll records when the application's name resolves to no address
NO_LOOKUP = "no lookup"


def web_server(page: str, delay_seconds: int = 0) -> str:
    """A Dockerfile for a web server that answers on port 8000 with `page`, and
    starts listening `delay_seconds` after its container starts. Its shell exits
    on SIGTERM, so a redeploy stops it without waiting for the stop timeout."""
    return (
        "FROM busybox:1.36\n"
        f"RUN mkdir /www && echo {page} > /www/index.html\n"
        f'CMD ["sh", "-c", "trap \'exit 0\' TERM; sleep {delay_seconds}; '
        'httpd -f -p 8000 -h /www & wait"]\n'
    )


class Repository:
    """A git repository on the test's disk, whose branch `main` a deployment
    clones over file://."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self._git("init", "--quiet", "--initial-branch=main")

    @property
    def url(self) -> str:
        return self.path.as_uri()

    def commit(self, dockerfile: str) -> str:
        """Commits `dockerfile` as the repository's Dockerfile and returns the
        commit's hash."""
        (self.path / "Dockerfile").write_text(dockerfile)
        self._git("add", "Dockerfile")
        self._git("commit", "--quiet", "--message", "Change the Dockerfile")
        return self._git("rev-parse", "HEAD").strip()

    def _git(self, *arguments: str) -> str:
        identity = [
            "-c",
            "user.name=Deployer",
            "-c",
            "user.email=deployer@deplocker.com",
        ]
        return subprocess.run(
            ["git", *identity, *arguments],
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "repository")


@pytest.fixture
async def api(
    committed_session_factory: async_sessionmaker[AsyncSession],
    committed_application: ApplicationModel,
    docker: aiodocker.Docker,
    caddy: httpx.AsyncClient,
) -> AsyncIterator[AsyncClient]:
    """A client of the API, signed in as the owner of `committed_application`'s
    organization. Each request has a session of its own, and deployments run on a
    real runner, which clones over file:// and builds and runs on the host's
    daemon. Afterwards the runner stops, and the containers and images of the
    applications deployed are removed."""

    async def session_per_request() -> AsyncIterator[AsyncSession]:
        async with committed_session_factory() as session:
            yield session

    runner = DeploymentRunner(
        DeploymentPipeline(
            committed_session_factory,
            GitService(allowed_protocols=("file",)),
            DockerService(docker),
            CaddyService(caddy),
        )
    )
    owner_id = committed_application.project.organization.owner_id
    app.dependency_overrides[get_db_session] = session_per_request
    app.dependency_overrides[get_current_session] = lambda: {"user_id": owner_id}
    app.dependency_overrides[get_deployment_runner] = lambda: runner
    app.dependency_overrides[get_caddy_service] = lambda: CaddyService(caddy)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost:8080"
        ) as client:
            yield client
    finally:
        await runner.shutdown()
        for dependency in (get_db_session, get_current_session, get_deployment_runner):
            app.dependency_overrides.pop(dependency, None)
        await remove_deployed(committed_session_factory, docker)


@pytest.fixture
async def application_id(
    api: AsyncClient, committed_application: ApplicationModel, repository: Repository
) -> uuid.UUID:
    """An application that deploys `repository` and serves on port 8000."""
    response = await api.post(
        "/applications",
        json={
            "name": "Website",
            "description": "A page served by busybox.",
            "project_id": str(committed_application.project_id),
            "git_url": repository.url,
            "port": 8000,
            "env_vars": {},
            "domain": "website.deplocker.com",
        },
    )
    assert response.status_code == HTTPStatus.CREATED, response.text
    return uuid.UUID(response.json()["id"])


async def remove_deployed(
    session_factory: async_sessionmaker[AsyncSession], docker: aiodocker.Docker
) -> None:
    """Removes the containers, under each role's name, and the images of every
    application the database holds, which are the test's alone:
    `committed_session_factory` deletes every row after each test."""
    async with session_factory() as session:
        application_ids = (await session.scalars(select(ApplicationModel.id))).all()
        tags = (await session.scalars(select(DeploymentModel.image_tag))).all()
    for identifier in application_ids:
        for role in ContainerRole:
            container = docker.containers.container(container_name(identifier, role))
            await unless_missing(container.delete(force=True))
    for tag in tags:
        if tag is not None:
            await unless_missing(docker.images.delete(tag, force=True))


async def unless_missing(call: Awaitable[Any]) -> None:
    """Awaits a call to the daemon, ignoring that its object is gone."""
    try:
        await call
    except aiodocker.DockerError as error:
        if error.status != HTTPStatus.NOT_FOUND:
            raise


async def start(api: AsyncClient, application_id: uuid.UUID) -> uuid.UUID:
    """Asks for a deployment of the application and returns its id."""
    response = await api.post(f"/applications/{application_id}/deploy")
    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    return uuid.UUID(response.json()["id"])


async def read(api: AsyncClient, url: str, **params: Any) -> dict[str, Any]:
    """What the API answers to a read of `url`, which must succeed."""
    response = await api.get(url, params=params)
    assert response.status_code == HTTPStatus.OK, response.text
    body: dict[str, Any] = response.json()
    return body


async def finished(api: AsyncClient, deployment_id: uuid.UUID) -> dict[str, Any]:
    """The deployment's record once it has finished, read as a client polls it."""
    async with asyncio.timeout(DEPLOYMENT_TIMEOUT_SECONDS):
        while True:
            record = await read(api, f"/deployments/{deployment_id}")
            if record["status"] in TERMINAL_STATUSES:
                return record
            await asyncio.sleep(0.2)


async def deploy(api: AsyncClient, application_id: uuid.UUID) -> dict[str, Any]:
    """Deploys the application and returns the deployment's finished record."""
    return await finished(api, await start(api, application_id))


async def until_logged(api: AsyncClient, deployment_id: uuid.UUID, text: str) -> None:
    """Waits until a build step of the deployment prints `text`, read from its
    log as a client reads it. Fails with the deployment's error if it finishes
    first."""
    offset = 0
    async with asyncio.timeout(DEPLOYMENT_TIMEOUT_SECONDS):
        while True:
            log = await read(api, f"/deployments/{deployment_id}/logs", offset=offset)
            if any(is_step_output(entry["line"], text) for entry in log["lines"]):
                return
            if log["complete"]:
                record = await read(api, f"/deployments/{deployment_id}")
                pytest.fail(f"The deployment finished first: {record['error_message']}")
            offset = log["next_offset"]
            await asyncio.sleep(0.2)


async def application(api: AsyncClient, application_id: uuid.UUID) -> dict[str, Any]:
    return await read(api, f"/applications/{application_id}")


async def page(application_id: uuid.UUID) -> str:
    """The page the application's container serves, reached by its name on the
    deployed applications' network."""
    async with httpx.AsyncClient() as client:
        response = await client.get(f"http://{container_name(application_id)}:8000/")
    return response.text


async def visit(domain: str) -> httpx.Response:
    """What Caddy answers a visitor of `domain`."""
    async with httpx.AsyncClient() as client:
        return await client.get("http://caddy:8082/", headers={"Host": domain})


async def exists(docker: aiodocker.Docker, container: str) -> bool:
    """Whether the daemon has a container of that id or name."""
    try:
        await docker.containers.container(container).show()
    except aiodocker.DockerError as error:
        if error.status == HTTPStatus.NOT_FOUND:
            return False
        raise
    return True


async def until_removed(docker: aiodocker.Docker, container: str) -> None:
    """Waits until the daemon has no container of that id or name."""
    async with asyncio.timeout(DEPLOYMENT_TIMEOUT_SECONDS):
        while await exists(docker, container):
            await asyncio.sleep(0.2)


async def answer(application_id: uuid.UUID) -> str:
    """What the application answers on a new connection to the address its name
    resolves to: its page, NO_LOOKUP when the name resolves to no address, the
    error of a request that fails, or the status of an answer that is not a
    success."""
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            container_name(application_id),
            8000,
            family=socket.AF_INET,
            type=socket.SOCK_STREAM,
        )
    except socket.gaierror:
        return NO_LOOKUP
    address = addresses[0][4][0]
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(f"http://{address}:8000/")
    except httpx.HTTPError as error:
        return repr(error)
    if response.status_code != HTTPStatus.OK:
        return f"Status {response.status_code}"
    return response.text


async def answers(application_id: uuid.UUID, stop: asyncio.Event) -> list[str]:
    """What the application answers to a poll every POLL_INTERVAL_SECONDS until
    `stop` is set, and to one last poll after."""
    outcomes: list[str] = []
    while not stop.is_set():
        outcomes.append(await answer(application_id))
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
    outcomes.append(await answer(application_id))
    return outcomes


async def test_a_deployment_serves_the_commit_of_its_repository(
    api: AsyncClient,
    application_id: uuid.UUID,
    repository: Repository,
    docker: aiodocker.Docker,
) -> None:
    commit = repository.commit(web_server("first version"))

    deployment = await deploy(api, application_id)

    assert deployment["status"] == "success", deployment["error_message"]
    assert deployment["commit_hash"] == commit
    log = await read(api, f"/deployments/{deployment['id']}/logs")
    assert log["lines"]
    assert log["complete"]
    running = await application(api, application_id)
    assert running["status"] == "running"
    assert running["container_id"] == deployment["container_id"]
    assert running["image_tag"] == deployment["image_tag"]
    container = await docker.containers.container(deployment["container_id"]).show()
    assert container["State"]["Running"]
    assert container["Config"]["Image"] == deployment["image_tag"]
    assert await page(application_id) == "first version\n"
    assert (await visit("website.deplocker.com")).text == "first version\n"


async def test_a_deleted_application_no_longer_answers_on_its_domain(
    api: AsyncClient,
    application_id: uuid.UUID,
    repository: Repository,
    docker: aiodocker.Docker,
) -> None:
    repository.commit(web_server("first version"))
    deployment = await deploy(api, application_id)
    assert (await visit("website.deplocker.com")).text == "first version\n"

    response = await api.delete(f"/applications/{application_id}")
    assert response.status_code == HTTPStatus.NO_CONTENT, response.text

    # The web app, which this stack leaves out, gets the domain
    answer = await visit("website.deplocker.com")
    assert answer.status_code == HTTPStatus.BAD_GATEWAY
    # The fixtures find what to remove in the records, now gone
    await docker.containers.container(container_name(application_id)).delete(force=True)
    await docker.images.delete(deployment["image_tag"], force=True)


async def test_a_redeploy_moves_the_application_to_its_changed_domain(
    api: AsyncClient, application_id: uuid.UUID, repository: Repository
) -> None:
    repository.commit(web_server("first version"))
    first = await deploy(api, application_id)
    assert first["status"] == "success", first["error_message"]
    response = await api.patch(
        f"/applications/{application_id}", json={"domain": "moved.deplocker.com"}
    )
    assert response.status_code == HTTPStatus.OK, response.text

    second = await deploy(api, application_id)

    assert second["status"] == "success", second["error_message"]
    assert (await visit("moved.deplocker.com")).text == "first version\n"
    # The web app, which this stack leaves out, gets the former domain
    former = await visit("website.deplocker.com")
    assert former.status_code == HTTPStatus.BAD_GATEWAY


async def test_a_redeploy_serves_the_new_commit_and_removes_the_previous_version(
    api: AsyncClient,
    application_id: uuid.UUID,
    repository: Repository,
    docker: aiodocker.Docker,
) -> None:
    repository.commit(web_server("first version"))
    first = await deploy(api, application_id)
    commit = repository.commit(web_server("second version"))

    second = await deploy(api, application_id)

    assert second["status"] == "success", second["error_message"]
    assert second["commit_hash"] == commit
    assert (await application(api, application_id))["container_id"] == second[
        "container_id"
    ]
    assert await page(application_id) == "second version\n"
    # The previous version is removed after the success is recorded
    await until_removed(docker, first["container_id"])


async def test_a_redeploy_keeps_the_application_answering(
    api: AsyncClient,
    application_id: uuid.UUID,
    repository: Repository,
    docker: aiodocker.Docker,
) -> None:
    repository.commit(web_server("first version"))
    first = await deploy(api, application_id)
    assert first["status"] == "success", first["error_message"]
    # The first version keeps answering through the new one's health check,
    # which lasts as long as the new one takes to listen
    repository.commit(web_server("second version", delay_seconds=3))

    stop = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        polling = group.create_task(answers(application_id, stop))
        second = await deploy(api, application_id)
        await until_removed(
            docker, container_name(application_id, ContainerRole.PREVIOUS)
        )
        stop.set()

    assert second["status"] == "success", second["error_message"]
    outcomes = polling.result()
    # The first version's page, then the second's, with at most lookups that find
    # nothing between them, from the switch's two renames
    runs = [outcome for outcome, _ in itertools.groupby(outcomes)]
    assert runs in (
        ["first version\n", "second version\n"],
        ["first version\n", NO_LOOKUP, "second version\n"],
    ), (runs, Counter(outcomes))


async def test_the_next_deploy_repairs_a_switch_cut_short(
    api: AsyncClient,
    application_id: uuid.UUID,
    repository: Repository,
    docker: aiodocker.Docker,
) -> None:
    repository.commit(web_server("first version"))
    first = await deploy(api, application_id)
    assert first["status"] == "success", first["error_message"]
    name = container_name(application_id)
    next_version = container_name(application_id, ContainerRole.NEXT)
    previous = container_name(application_id, ContainerRole.PREVIOUS)
    # A switch cut between its two renames: the serving version has stepped
    # aside, and the next version has yet to take the name
    await DockerService(docker).run_container(
        application_id,
        first["image_tag"],
        {},
        ResourceLimits(memory_mb=64, cpus=0.5),
        ContainerRole.NEXT,
    )
    await docker.containers.container(name).rename(previous)
    repository.commit(web_server("second version"))

    second = await deploy(api, application_id)

    assert second["status"] == "success", second["error_message"]
    assert await page(application_id) == "second version\n"
    serving = await docker.containers.container(name).show()
    assert serving["Id"] == second["container_id"]
    assert not await exists(docker, next_version)
    await until_removed(docker, previous)


async def test_a_commit_that_fails_to_build_leaves_the_running_version_serving(
    api: AsyncClient, application_id: uuid.UUID, repository: Repository
) -> None:
    repository.commit(web_server("first version"))
    first = await deploy(api, application_id)
    repository.commit(FAILS_TO_BUILD)

    failed = await deploy(api, application_id)

    assert failed["status"] == "failed"
    assert failed["error_message"].startswith("Build failed")
    running = await application(api, application_id)
    assert running["status"] == "running"
    assert running["container_id"] == first["container_id"]
    assert await page(application_id) == "first version\n"


async def test_a_new_version_that_exits_is_removed_and_the_running_one_serves_on(
    api: AsyncClient,
    application_id: uuid.UUID,
    repository: Repository,
    docker: aiodocker.Docker,
) -> None:
    repository.commit(web_server("first version"))
    first = await deploy(api, application_id)
    repository.commit(EXITS)

    failed = await deploy(api, application_id)

    next_version = container_name(application_id, ContainerRole.NEXT)
    assert failed["status"] == "failed"
    assert failed["error_message"].startswith(f"Container {next_version} exited")
    assert not await exists(docker, next_version)
    assert await page(application_id) == "first version\n"
    running = await application(api, application_id)
    assert running["status"] == "running"
    assert running["container_id"] == first["container_id"]


async def test_a_cancel_during_the_build_stops_it(
    api: AsyncClient, application_id: uuid.UUID, repository: Repository
) -> None:
    repository.commit(SLEEPS_WHILE_BUILDING)
    deployment_id = await start(api, application_id)
    await until_logged(api, deployment_id, "sleeping")

    response = await api.post(f"/deployments/{deployment_id}/cancel")

    assert response.status_code == HTTPStatus.ACCEPTED, response.text
    deployment = await finished(api, deployment_id)
    assert deployment["status"] == "cancelled"
    assert deployment["error_message"] == CANCELLED
    assert docker_processes() == []
