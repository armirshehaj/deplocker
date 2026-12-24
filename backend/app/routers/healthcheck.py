import asyncio

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import redis
from app.core.database import get_db_session
from app.services.docker import DockerService
from app.utils.docker.service import get_docker_service

router = APIRouter()

# How long the Docker daemon may take to answer: less than the 5 seconds the api
# container's healthcheck waits, so a daemon that hangs is still reported
DAEMON_CHECK_TIMEOUT_SECONDS = 3


@router.get("/health", summary="Platform operational status information endpoint")
async def healthcheck(
    db_session: AsyncSession = Depends(get_db_session),
    docker: DockerService = Depends(get_docker_service),
) -> JSONResponse:
    checks = {}
    overall_ok = True

    try:
        await db_session.execute(text("SELECT 1"))
        checks["database"] = "ok"

    except Exception as e:
        checks["database"] = f"Error: {e!s}"
        overall_ok = False

    try:
        await redis.client.ping()  # type: ignore[misc]
        checks["cache"] = "ok"

    except Exception as e:
        checks["cache"] = f"Error: {e!s}"
        overall_ok = False

    try:
        async with asyncio.timeout(DAEMON_CHECK_TIMEOUT_SECONDS):
            await docker.daemon_version()
        checks["docker"] = "ok"

    except TimeoutError:
        checks["docker"] = (
            f"Error: Docker daemon gave no answer within {DAEMON_CHECK_TIMEOUT_SECONDS}s"
        )
        overall_ok = False

    except Exception as e:
        checks["docker"] = f"Error: {e!s}"
        overall_ok = False

    status_code = (
        status.HTTP_200_OK if overall_ok else status.HTTP_503_SERVICE_UNAVAILABLE
    )

    return JSONResponse(
        status_code=status_code,
        content={"status": "ok" if overall_ok else "degraded", "checks": checks},
    )
