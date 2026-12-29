import uuid
from collections.abc import Callable
from datetime import datetime

import pytest
from faker import Faker
from httpx import AsyncClient, Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis
from app.core.conf import settings
from app.models import ApplicationModel
from app.schemas.applications import ApplicationResponse
from app.services.docker import ResourceLimits
from tests.deployment_fakes import FakeDockerService

fake = Faker()
APPLICATION_ID = uuid.UUID(int=0)
APPLICATION_ROUTES = [
    ("POST", "/applications"),
    ("GET", "/applications"),
    ("GET", f"/applications/{APPLICATION_ID}"),
    ("GET", f"/applications/{APPLICATION_ID}/stats"),
    ("PATCH", f"/applications/{APPLICATION_ID}"),
    ("DELETE", f"/applications/{APPLICATION_ID}"),
]


@pytest.fixture
async def other_project_application(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    project_factory: Callable,
) -> Response:
    """An application named as `application_create_test`, in another project of
    the same organization."""
    other_project = await project_factory(name="Other", description=fake.sentence())
    payload = {
        "project_id": other_project.json()["id"],
        "name": application_create_test.json()["name"],
        "description": fake.sentence(),
        "git_url": fake.url(),
        "env_vars": {},
        "domain": "other.deplocker.com",
    }

    response = await authenticated_client.post("/applications", json=payload)
    assert response.status_code == 201

    return response


@pytest.mark.anyio
async def test_list_applications(
    application_factory: Callable, authenticated_client: AsyncClient
) -> None:
    for _ in range(10):
        await application_factory(
            name=fake.name(),
            description=fake.sentence(),
            git_url=fake.url(),
            env_vars={"DB_USER": fake.user_name(), "DB_PASSWORD": fake.password()},
            domain=fake.unique.domain_name(),
        )

    response = await authenticated_client.get("/applications")
    response_data = response.json()
    assert type(response_data) is list
    assert len(response_data) == 10


@pytest.mark.anyio
async def test_a_list_of_applications_leaves_out_their_environment_variables(
    application_factory: Callable, authenticated_client: AsyncClient
) -> None:
    application = await application_factory(
        name="Deplocker API",
        description=fake.sentence(),
        git_url=fake.url(),
        env_vars={"API_TOKEN": "s3cr3t-token"},
        domain=fake.domain_name(),
    )

    listed = await authenticated_client.get("/applications")
    assert listed.status_code == 200
    assert [a["id"] for a in listed.json()] == [application.json()["id"]]
    assert "env_vars" not in listed.json()[0]
    assert "s3cr3t-token" not in listed.text


@pytest.mark.anyio
async def test_list_applications_of_a_project(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    other_project_application: Response,
) -> None:
    for application in (
        application_create_test.json(),
        other_project_application.json(),
    ):
        response = await authenticated_client.get(
            "/applications", params={"project_id": application["project_id"]}
        )
        assert response.status_code == 200
        assert [a["id"] for a in response.json()] == [application["id"]]


@pytest.mark.anyio
async def test_list_applications_of_a_project_without_any(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    project_factory: Callable,
) -> None:
    empty_project = await project_factory(name="Empty", description=fake.sentence())

    response = await authenticated_client.get(
        "/applications", params={"project_id": empty_project.json()["id"]}
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.anyio
async def test_list_applications_of_a_project_by_name(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    other_project_application: Response,
    application_factory: Callable,
) -> None:
    application = application_create_test.json()
    await application_factory(
        name="Deplocker UI",
        description=fake.sentence(),
        git_url=fake.url(),
        env_vars={},
        domain="deplocker-ui.armir.dev",
    )

    response = await authenticated_client.get(
        "/applications",
        params={"project_id": application["project_id"], "name": application["name"]},
    )
    assert response.status_code == 200
    assert [a["id"] for a in response.json()] == [application["id"]]


@pytest.mark.anyio
async def test_list_applications_of_a_malformed_project_id(
    authenticated_client: AsyncClient,
) -> None:
    response = await authenticated_client.get(
        "/applications", params={"project_id": "deplocker"}
    )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_get_application_by_id(
    application_create_test: Response, authenticated_client: AsyncClient
) -> None:
    new_application_data = application_create_test.json()
    new_application_id = new_application_data["id"]

    response = await authenticated_client.get(f"/applications/{new_application_id}")
    assert response.status_code == 200

    try:
        response_data = response.json()
        schema_object = ApplicationResponse(**response_data)

        assert str(schema_object.project_id) == new_application_data["project_id"]
        assert schema_object.name == new_application_data["name"]
        assert schema_object.description == new_application_data["description"]
        assert schema_object.git_url == new_application_data["git_url"]
        assert schema_object.env_vars == new_application_data["env_vars"]
        assert schema_object.domain == new_application_data["domain"]

        # Defaults for the fields the payload leaves out
        assert schema_object.branch == "main"
        assert schema_object.dockerfile_path == "./Dockerfile"
        assert schema_object.port == 8000
        assert schema_object.desired_replicas == 1

        assert schema_object.memory_limit_mb == settings.DOCKER_MEMORY_LIMIT_MB
        assert schema_object.cpu_limit == settings.DOCKER_CPU_LIMIT

        # Nothing is deployed yet
        assert response_data["status"] == "created"
        assert response_data["container_id"] is None
        assert response_data["image_tag"] is None
        assert response_data["last_deployed_at"] is None
        assert response_data["routed_domain"] is None
        assert response_data["url"] is None

    except ValidationError as e:
        pytest.fail(f"Response validation failed: {e.errors()}")


@pytest.mark.anyio
async def test_an_applications_times_are_sent_in_utc(
    application_create_test: Response,
    authenticated_client: AsyncClient,
    test_db_session: AsyncSession,
) -> None:
    application_id = application_create_test.json()["id"]
    application = await test_db_session.get_one(
        ApplicationModel, uuid.UUID(application_id)
    )
    application.last_deployed_at = datetime(2026, 12, 28, 20, 15, 55)
    await test_db_session.commit()
    await test_db_session.refresh(application)

    response = await authenticated_client.get(f"/applications/{application_id}")

    assert response.status_code == 200
    shown = response.json()
    assert shown["last_deployed_at"] == "2026-12-28T20:15:55Z"
    assert shown["created_at"].endswith("Z")
    assert shown["updated_at"].endswith("Z")


@pytest.mark.anyio
async def test_a_changed_domain_keeps_the_routed_one_until_the_next_deployment(
    application_create_test: Response,
    authenticated_client: AsyncClient,
    test_db_session: AsyncSession,
) -> None:
    application_id = application_create_test.json()["id"]
    application = await test_db_session.get_one(
        ApplicationModel, uuid.UUID(application_id)
    )
    application.routed_domain = application.domain
    await test_db_session.commit()

    updated = await authenticated_client.patch(
        f"/applications/{application_id}", json={"domain": "moved.deplocker.com"}
    )
    assert updated.status_code == 200

    detail = await authenticated_client.get(f"/applications/{application_id}")
    [listed] = (await authenticated_client.get("/applications")).json()
    for shown in (detail.json(), listed):
        assert shown["domain"] == "moved.deplocker.com"
        assert shown["routed_domain"] == "deplocker-api.armir.dev"
        assert shown["url"] == "http://deplocker-api.armir.dev:8082"


@pytest.mark.anyio
async def test_a_client_cannot_set_the_routed_domain(
    authenticated_client: AsyncClient, project_create_test: Response
) -> None:
    chosen = {
        "routed_domain": "chosen.deplocker.com",
        "url": "https://chosen.deplocker.com",
    }
    payload = {
        "project_id": project_create_test.json()["id"],
        "name": "Deplocker API",
        "description": fake.sentence(),
        "git_url": fake.url(),
        "env_vars": {},
        "domain": fake.domain_name(),
    }

    created = await authenticated_client.post("/applications", json=payload | chosen)
    assert created.status_code == 201
    updated = await authenticated_client.patch(
        f"/applications/{created.json()['id']}", json=chosen
    )
    assert updated.status_code == 200

    for application in (created.json(), updated.json()):
        assert application["routed_domain"] is None
        assert application["url"] is None


@pytest.mark.anyio
async def test_update_leaves_resource_limits_unchanged(
    application_create_test: Response, authenticated_client: AsyncClient
) -> None:
    application = application_create_test.json()

    response = await authenticated_client.patch(
        f"/applications/{application['id']}",
        json={"memory_limit_mb": 65536, "cpu_limit": 64},
    )

    assert response.status_code == 200
    assert response.json()["memory_limit_mb"] == application["memory_limit_mb"]
    assert response.json()["cpu_limit"] == application["cpu_limit"]


# "deplocker-api" is a different name, but shares the existing application's slug.
@pytest.mark.anyio
@pytest.mark.parametrize("name", ["Deplocker API", "deplocker-api"])
async def test_create_application_with_taken_name(
    authenticated_client: AsyncClient, application_create_test: Response, name: str
) -> None:
    existing_application = application_create_test.json()
    assert existing_application["name"] == "Deplocker API"

    payload = {
        "project_id": existing_application["project_id"],
        "name": name,
        "description": fake.sentence(),
        "git_url": fake.url(),
        "env_vars": {},
        "domain": fake.domain_name(),
    }

    response = await authenticated_client.post("/applications", json=payload)
    assert response.status_code == 409
    assert response.json()["detail"] == [
        {
            "type": "taken",
            "loc": ["body", "name"],
            "msg": f"The name '{name}' is already taken in this project!",
        }
    ]


@pytest.mark.anyio
@pytest.mark.parametrize("domain", ["*", "https://shop.example.com", "10.0.0.1"])
async def test_create_and_update_application_with_a_malformed_domain(
    authenticated_client: AsyncClient, application_create_test: Response, domain: str
) -> None:
    application = application_create_test.json()
    payload = {
        "project_id": application["project_id"],
        "name": "Other",
        "description": fake.sentence(),
        "git_url": fake.url(),
        "env_vars": {},
        "domain": domain,
    }

    response = await authenticated_client.post("/applications", json=payload)
    assert response.status_code == 422

    response = await authenticated_client.patch(
        f"/applications/{application['id']}", json={"domain": domain}
    )
    assert response.status_code == 422


# The second is the existing application's domain in another case
@pytest.mark.anyio
@pytest.mark.parametrize(
    "domain", ["deplocker-api.armir.dev", "Deplocker-API.armir.dev"]
)
async def test_create_application_with_taken_domain(
    authenticated_client: AsyncClient, application_create_test: Response, domain: str
) -> None:
    payload = {
        "project_id": application_create_test.json()["project_id"],
        "name": "Other",
        "description": fake.sentence(),
        "git_url": fake.url(),
        "env_vars": {},
        "domain": domain,
    }

    response = await authenticated_client.post("/applications", json=payload)
    assert response.status_code == 409
    assert response.json()["detail"] == [
        {
            "type": "taken",
            "loc": ["body", "domain"],
            "msg": "The domain 'deplocker-api.armir.dev' is already taken by "
            "another application!",
        }
    ]


@pytest.mark.anyio
async def test_update_application_to_taken_domain(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    application_factory: Callable,
) -> None:
    other_application = await application_factory(
        name="Other",
        description=fake.sentence(),
        git_url=fake.url(),
        env_vars={},
        domain="other.deplocker.com",
    )
    other_application_id = other_application.json()["id"]

    response = await authenticated_client.patch(
        f"/applications/{other_application_id}",
        json={"domain": application_create_test.json()["domain"]},
    )
    assert response.status_code == 409
    assert response.json()["detail"][0]["loc"] == ["body", "domain"]

    response = await authenticated_client.get(f"/applications/{other_application_id}")
    assert response.json()["domain"] == "other.deplocker.com"


@pytest.mark.anyio
async def test_rename_application_to_unsluggable_name(
    authenticated_client: AsyncClient, application_create_test: Response
) -> None:
    application_id = application_create_test.json()["id"]

    response = await authenticated_client.patch(
        f"/applications/{application_id}", json={"name": "!!!"}
    )
    assert response.status_code == 422


@pytest.mark.anyio
async def test_create_application_with_credentials_in_its_git_url(
    authenticated_client: AsyncClient, project_create_test: Response
) -> None:
    payload = {
        "project_id": project_create_test.json()["id"],
        "name": "Deplocker API",
        "description": fake.sentence(),
        "git_url": "https://s3cr3t-token@github.com/armir-eng/deplocker-api",
        "env_vars": {},
        "domain": fake.domain_name(),
    }

    response = await authenticated_client.post("/applications", json=payload)
    assert response.status_code == 422

    listed = await authenticated_client.get("/applications")
    assert "s3cr3t-token" not in listed.text


@pytest.mark.anyio
@pytest.mark.parametrize("value", [False, 4, None, {"beta": True}])
async def test_create_application_with_an_environment_variable_not_text(
    authenticated_client: AsyncClient, project_create_test: Response, value: object
) -> None:
    payload = {
        "project_id": project_create_test.json()["id"],
        "name": "Deplocker API",
        "description": fake.sentence(),
        "git_url": fake.url(),
        "env_vars": {"DEBUG": value},
        "domain": fake.domain_name(),
    }

    response = await authenticated_client.post("/applications", json=payload)
    assert response.status_code == 422


@pytest.mark.anyio
async def test_update_application_with_credentials_in_its_git_url(
    authenticated_client: AsyncClient, application_create_test: Response
) -> None:
    application_id = application_create_test.json()["id"]

    response = await authenticated_client.patch(
        f"/applications/{application_id}",
        json={"git_url": "https://s3cr3t-token@github.com/armir-eng/deplocker-api"},
    )
    assert response.status_code == 422

    stored = await authenticated_client.get(f"/applications/{application_id}")
    assert stored.json()["git_url"] == application_create_test.json()["git_url"]


@pytest.mark.anyio
async def test_update_application_with_null_environment_variables(
    authenticated_client: AsyncClient, application_create_test: Response
) -> None:
    application_id = application_create_test.json()["id"]

    response = await authenticated_client.patch(
        f"/applications/{application_id}", json={"env_vars": None}
    )
    assert response.status_code == 422

    stored = await authenticated_client.get(f"/applications/{application_id}")
    assert stored.json()["env_vars"] == application_create_test.json()["env_vars"]


@pytest.mark.anyio
async def test_rename_application_regenerates_slug(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    application_factory: Callable,
) -> None:
    application_id = application_create_test.json()["id"]

    response = await authenticated_client.patch(
        f"/applications/{application_id}", json={"name": "Deplocker Backend"}
    )
    assert response.status_code == 200
    assert response.json()["slug"] == "deplocker-backend"

    # The old name and slug are free again.
    await application_factory(
        name="Deplocker API",
        description=fake.sentence(),
        git_url=fake.url(),
        env_vars={},
        domain=fake.domain_name(),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["Deplocker API", "deplocker-api"])
async def test_rename_application_to_taken_name(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    application_factory: Callable,
    name: str,
) -> None:
    other_application = await application_factory(
        name="Other",
        description=fake.sentence(),
        git_url=fake.url(),
        env_vars={},
        domain=fake.domain_name(),
    )
    other_application_id = other_application.json()["id"]

    response = await authenticated_client.patch(
        f"/applications/{other_application_id}", json={"name": name}
    )
    assert response.status_code == 409
    assert response.json()["detail"][0]["loc"] == ["body", "name"]

    response = await authenticated_client.get(f"/applications/{other_application_id}")
    assert response.json()["name"] == "Other"


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "path"), APPLICATION_ROUTES)
@pytest.mark.parametrize("session_id", [None, "invalid-session"])
async def test_applications_require_authentication(
    client: AsyncClient, method: str, path: str, session_id: str | None
) -> None:
    if session_id is not None:
        client.cookies.set("session_id", session_id)

    response = await client.request(method, path)
    assert response.status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize(("method", "path"), APPLICATION_ROUTES)
async def test_applications_reject_expired_session(
    authenticated_client: AsyncClient, method: str, path: str
) -> None:
    # A session expires when Redis drops its key at the end of the TTL; deleting
    # the key reaches the same state without waiting for it.
    session_key = f"session:{authenticated_client.cookies['session_id']}"
    assert await redis.client.delete(session_key) == 1

    response = await authenticated_client.request(method, path)
    assert response.status_code == 401


@pytest.mark.anyio
async def test_stats_of_a_running_application(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    fake_docker: FakeDockerService,
) -> None:
    application_id = application_create_test.json()["id"]
    await fake_docker.run_container(
        uuid.UUID(application_id),
        "busybox:1.36",
        {},
        ResourceLimits(memory_mb=64, cpus=0.5),
    )

    response = await authenticated_client.get(f"/applications/{application_id}/stats")

    assert response.status_code == 200
    assert response.json() == {
        "cpus_used": 0.125,
        "memory_used_mb": 48.5,
        "network_received_mb": 1.25,
        "network_sent_mb": 0.75,
    }


@pytest.mark.anyio
async def test_stats_of_an_application_that_does_not_run(
    authenticated_client: AsyncClient, application_create_test: Response
) -> None:
    application_id = application_create_test.json()["id"]

    response = await authenticated_client.get(f"/applications/{application_id}/stats")

    assert response.status_code == 409
    assert response.json() == {"detail": "The application is not running"}


@pytest.mark.anyio
async def test_stats_without_the_docker_daemon(
    authenticated_client: AsyncClient,
    application_create_test: Response,
    fake_docker: FakeDockerService,
) -> None:
    application_id = application_create_test.json()["id"]
    fake_docker.unreachable = True

    response = await authenticated_client.get(f"/applications/{application_id}/stats")

    assert response.status_code == 503
    # The daemon's own error stays in the log
    assert response.json() == {
        "detail": "The application's figures cannot be read at the moment"
    }
