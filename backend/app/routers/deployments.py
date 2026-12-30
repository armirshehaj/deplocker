import asyncio
import contextlib
import uuid
from collections.abc import Sequence

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db_session
from app.models.deployments import DeploymentModel
from app.schemas.deployments import (
    DeploymentListItem,
    DeploymentLogResponse,
    DeploymentResponse,
)
from app.schemas.organizations import OrganizationRole
from app.services.deployment import (
    DeploymentFinishedError,
    DeploymentInProgressError,
    DeploymentService,
)
from app.utils.auth.shared import get_current_session
from app.utils.deployments.logs import InvalidLogOffsetError
from app.utils.deployments.progress import follow_log
from app.utils.deployments.transitions import TERMINAL_STATUSES
from app.utils.organizations.membership import (
    ensure_organization_member,
    get_member_deployment,
)
from app.utils.organizations.roles import require_role
from app.utils.websockets.connection import ensure_same_origin, wait_for_disconnect

router = APIRouter()


@router.get(
    "/{id}", summary="Get deployment data by ID", response_model=DeploymentResponse
)
async def get_deployment_id(
    id: uuid.UUID,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> DeploymentModel:
    service = DeploymentService(db_session)
    deployment = await service.get_deployment(auth_session["user_id"], id)

    return deployment


@router.get(
    "/{id}/logs",
    summary="Read a deployment's log after an offset",
    response_model=DeploymentLogResponse,
)
async def read_deployment_log(
    id: uuid.UUID,
    offset: int = Query(
        0, ge=0, description="The `next_offset` of the previous read, 0 at first."
    ),
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> DeploymentLogResponse:
    service = DeploymentService(db_session)
    deployment = await service.get_deployment(auth_session["user_id"], id)
    # Read before the log: a deployment that has finished has written all of it
    complete = deployment.status in TERMINAL_STATUSES

    try:
        lines, next_offset = await service.read_log(deployment, offset)
    except InvalidLogOffsetError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)
        ) from error

    return DeploymentLogResponse(
        lines=lines, next_offset=next_offset, complete=complete
    )


@router.websocket("/{id}/logs/live", dependencies=[Depends(ensure_same_origin)])
async def stream_deployment_log(
    websocket: WebSocket,
    id: uuid.UUID,
    offset: int = Query(0, ge=0),
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> None:
    """Sends a deployment's log after `offset`, then each new line, until the
    deployment has finished. Every message is a DeploymentLogResponse, whose
    `next_offset` a client that lost its connection starts from again."""
    service = DeploymentService(db_session)
    deployment = await service.get_deployment(auth_session["user_id"], id)

    await websocket.accept()
    disconnected = asyncio.create_task(wait_for_disconnect(websocket))
    try:
        with contextlib.suppress(WebSocketDisconnect):
            try:
                async for read in follow_log(db_session, deployment.id, offset):
                    # Checked at every read: while the build writes nothing, no
                    # message fails to tell that the client has left
                    if disconnected.done():
                        return
                    if read.lines or read.complete:
                        await websocket.send_text(read.model_dump_json())
            except InvalidLogOffsetError as error:
                await websocket.close(status.WS_1008_POLICY_VIOLATION, str(error))
            else:
                await websocket.close()
    finally:
        disconnected.cancel()


@router.get(
    "",
    summary="List an organization's deployments, newest first",
    response_model=list[DeploymentListItem],
)
async def list_deployments(
    org_id: uuid.UUID,
    auth_session: dict = Depends(get_current_session),
    db_session: AsyncSession = Depends(get_db_session),
) -> Sequence[DeploymentModel]:
    await ensure_organization_member(db_session, auth_session["user_id"], org_id)

    return await DeploymentService(db_session).list_organization_deployments(org_id)


@router.post(
    "/{id}/cancel",
    summary="Cancel a deployment in progress",
    status_code=202,
    response_model=DeploymentResponse,
)
async def cancel_deployment(
    deployment: DeploymentModel = Depends(
        require_role(get_member_deployment, OrganizationRole.MEMBER)
    ),
    db_session: AsyncSession = Depends(get_db_session),
) -> DeploymentModel:
    try:
        await DeploymentService(db_session).cancel_deployment(deployment)
    except DeploymentFinishedError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The deployment has already finished",
        ) from error

    return deployment


@router.delete("/{id}", status_code=204, summary="Clear up a specific deployment")
async def delete_deployment(
    deployment: DeploymentModel = Depends(
        require_role(get_member_deployment, OrganizationRole.OWNER)
    ),
    db_session: AsyncSession = Depends(get_db_session),
) -> None:
    service = DeploymentService(db_session)
    try:
        await service.delete_deployment(deployment)
    except DeploymentInProgressError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The deployment is in progress; cancel it first",
        ) from error
