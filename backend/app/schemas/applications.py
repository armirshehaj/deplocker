import uuid
from enum import Enum

from pydantic import BaseModel, NonNegativeInt, computed_field, field_validator

from app.utils.domains.hostnames import Hostname
from app.utils.domains.urls import application_url
from app.utils.git.urls import RepositoryUrl
from app.utils.text.slug_generator import SluggableName
from app.utils.times.utc import UtcDatetime


class AppStatus(Enum):
    CREATED = "created"
    DEPLOYING = "deploying"
    RUNNING = "running"
    UNHEALTHY = "unhealthy"  # Running, but failing health checks
    STOPPED = "stopped"
    FAILED = "failed"
    DELETING = "deleting"


class ApplicationBase(BaseModel):
    name: SluggableName
    description: str
    git_url: RepositoryUrl
    branch: str = "main"
    dockerfile_path: str = "./Dockerfile"
    port: NonNegativeInt = 8000
    domain: Hostname
    desired_replicas: int = 1
    project_id: uuid.UUID


class ApplicationCreate(ApplicationBase):
    env_vars: dict[str, str]


class ApplicationUpdate(BaseModel):
    name: SluggableName | None = None
    description: str | None = None
    git_url: RepositoryUrl | None = None
    branch: str | None = None
    dockerfile_path: str | None = None
    port: int | None = None
    env_vars: dict[str, str] | None = None
    domain: Hostname | None = None
    desired_replicas: int | None = None

    @field_validator("env_vars")
    @classmethod
    def refuse_null_env_vars(
        cls, env_vars: dict[str, str] | None
    ) -> dict[str, str] | None:
        """Refuses null, which would be stored as JSON null in place of the
        variables. Left out, the field keeps them; `{}` removes them all."""
        if env_vars is None:
            raise ValueError("env_vars cannot be null; send {} to remove them all")
        return env_vars


class ApplicationStatsResponse(BaseModel):
    """What an application's container uses, in the units of the application's
    `cpu_limit` and `memory_limit_mb`. The network figures are totals since the
    container started."""

    cpus_used: float
    memory_used_mb: float
    network_received_mb: float
    network_sent_mb: float


class ApplicationSummary(ApplicationBase):
    """An application as a list shows it: without its environment variables,
    which can hold secrets."""

    id: uuid.UUID
    slug: str
    # Validated when written, not when read
    domain: str
    # The domain that leads to the application now; a changed `domain` replaces it
    # when the next deployment succeeds
    routed_domain: str | None = None
    # Read-only: the platform sets them, so a tenant cannot raise its own
    memory_limit_mb: int
    cpu_limit: float
    status: AppStatus
    # The container the application runs, and the image it was started from
    container_id: str | None = None
    image_tag: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    last_deployed_at: UtcDatetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def url(self) -> str | None:
        """The address the application answers at now, or null when no domain
        leads to it."""
        if self.routed_domain is None:
            return None
        return application_url(self.routed_domain)


class ApplicationResponse(ApplicationSummary):
    env_vars: dict[str, str]
