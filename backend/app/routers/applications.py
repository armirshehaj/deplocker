import logging
import uuid
from collections.abc import Sequence

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.models.applications import ApplicationModel
from app.models.deployments import DeploymentModel
from app.schemas.applications import (
    ApplicationCreate,
    ApplicationResponse,
    ApplicationStatsResponse,
    ApplicationSummary,
    ApplicationUpdate,
)
from app.schemas.deployments import DeploymentResponse
from app.schemas.organizations import OrganizationRole
from app.services.caddy import CaddyService
from app.services.deployment import DeploymentInProgressError, DeploymentService
from app.services.deployment_runner import DeploymentRunner
from app.services.docker import DockerError, DockerService
from app.utils.auth.shared import get_current_session
from app.utils.deployments.in_progress import deployment_in_progress
from app.utils.deployments.logs import deployment_log_uris, remove_logs
from app.utils.deployments.runner import get_deployment_runner
from app.utils.docker.service import get_docker_service
from app.utils.docker.stats import ContainerStats
from app.utils.naming.conflicts import commit_unless_name_taken
from app.utils.organizations.membership import (
    get_member_application,
    get_member_project,
    select_member_applications,
)
from app.utils.organizations.roles import require_role
from app.utils.routing.caddy import get_caddy_service, remove_routes
from app.utils.text.slug_generator import generate_slug

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post(
    "",
    summary="Application creation endpoint",
    status_code=201,
    response_model=ApplicationResponse,
)
async def create_application(
    payload: ApplicationCreate,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> ApplicationModel:
    await get_member_project(
        db_session, auth_session["user_id"], payload.project_id, OrganizationRole.ADMIN
    )

    new_application = ApplicationModel(
        name=payload.name,
        slug=generate_slug(payload.name),
        project_id=payload.project_id,
        description=payload.description,
        git_url=payload.git_url,
        branch=payload.branch,
        dockerfile_path=payload.dockerfile_path,
        port=payload.port,
        env_vars=payload.env_vars,
        domain=payload.domain,
    )

    db_session.add(new_application)
    await commit_unless_name_taken(
        db_session,
        f"The name '{payload.name}' is already taken in this project!",
        f"The domain '{payload.domain}' is already taken by another application!",
    )
    await db_session.refresh(new_application)

    return new_application


@router.get(
    "",
    summary="List applications, optionally filtered by project and name",
    response_model=list[ApplicationSummary],
)
async def list_applications(
    project_id: uuid.UUID | None = None,
    name: str | None = None,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Sequence[ApplicationModel]:
    query = select_member_applications(auth_session["user_id"])

    if project_id is not None:
        query = query.where(ApplicationModel.project_id == project_id)
    if name is not None:
        query = query.where(ApplicationModel.name == name)

    result = await db_session.execute(query)
    return result.scalars().all()


@router.get(
    "/{id}",
    summary="Get application by ID",
    response_model=ApplicationResponse,
)
async def get_application_by_id(
    id: uuid.UUID,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> ApplicationModel:
    return await get_member_application(db_session, auth_session["user_id"], id)


@router.get(
    "/{id}/stats",
    summary="Read the CPU, memory and network a running application uses",
    response_model=ApplicationStatsResponse,
)
async def get_application_stats(
    id: uuid.UUID,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
    docker: DockerService = Depends(get_docker_service),
) -> ContainerStats:
    application = await get_member_application(db_session, auth_session["user_id"], id)
    # Gives the database connection back while the daemon measures
    await db_session.commit()

    try:
        stats = await docker.container_stats(application.id)
    except DockerError as error:
        logger.exception("The figures of application %s were not read", application.id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The application's figures cannot be read at the moment",
        ) from error
    if stats is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The application is not running",
        )

    return stats


@router.patch(
    "/{id}",
    summary="Application details update endpoint",
    response_model=ApplicationResponse,
)
async def update_application(
    payload: ApplicationUpdate,
    app_record: ApplicationModel = Depends(
        require_role(get_member_application, OrganizationRole.ADMIN)
    ),
    db_session: AsyncSession = Depends(get_db_session),
) -> ApplicationModel:
    update_data = payload.model_dump(exclude_unset=True)

    for field, value in update_data.items():
        setattr(app_record, field, value)

    if payload.name is not None:
        app_record.slug = generate_slug(payload.name)

    await commit_unless_name_taken(
        db_session,
        f"The name '{payload.name}' is already taken in this project!",
        f"The domain '{payload.domain}' is already taken by another application!",
    )
    await db_session.refresh(app_record)

    return app_record


@router.post(
    "/{id}/deploy",
    summary="Deploy an application in the background",
    status_code=202,
    response_model=DeploymentResponse,
)
async def deploy_application(
    id: uuid.UUID,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
    runner: DeploymentRunner = Depends(get_deployment_runner),
) -> DeploymentModel:
    application = await get_member_application(db_session, auth_session["user_id"], id)
    try:
        deployment = await DeploymentService(db_session).create_deployment(
            application.id
        )
    except DeploymentInProgressError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A deployment of this application is in progress",
        ) from error
    runner.start(deployment.id)

    return deployment


@router.delete(
    "/{id}",
    status_code=204,
    summary="Project deletion endpoint",
)
async def delete_application(
    app_record: ApplicationModel = Depends(
        require_role(get_member_application, OrganizationRole.OWNER)
    ),
    db_session: AsyncSession = Depends(get_db_session),
    caddy: CaddyService = Depends(get_caddy_service),
) -> None:
    if await deployment_in_progress(db_session, ApplicationModel.id == app_record.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A deployment of this application is in progress; cancel it first",
        )
    log_uris = await deployment_log_uris(
        db_session, ApplicationModel.id == app_record.id
    )

    await db_session.delete(app_record)
    await db_session.commit()
    remove_logs(log_uris)
    await remove_routes(caddy, [app_record.id])
