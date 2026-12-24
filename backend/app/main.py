import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.cache import redis
from app.core.caddy import caddy_client
from app.core.docker import docker_client
from app.core.migrations import ensure_schema_is_current
from app.logging_conf.setup import setup_logging
from app.middlewares.logging_handler import LoggingMiddleware, answer_unhandled_error
from app.routers import (
    applications_router,
    auth_router,
    deployments_router,
    healtcheck_router,
    orgs_router,
    projects_router,
)
from app.services.caddy import CaddyService
from app.services.deployment_pipeline import DeploymentPipeline
from app.services.deployment_runner import DeploymentRunner
from app.services.docker import DockerService
from app.services.git import GitService
from app.utils.routing.sync import keep_routes_synced

setup_logging()
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[dict[str, object], None]:
    from .core.database import async_engine, async_session

    logger.info("Application starting up...")

    await ensure_schema_is_current(async_engine)

    async with docker_client() as client, caddy_client() as admin_api:
        docker, caddy = DockerService(client), CaddyService(admin_api)
        # Refuses to start without the Docker daemon, or the network the deployed
        # applications join
        logger.info("Docker daemon %s is reachable", await docker.daemon_version())
        await docker.ensure_network()

        pipeline = DeploymentPipeline(async_session, GitService(), docker, caddy)
        # Before the runner starts any deployment, so that it fails none of the
        # API's own
        if interrupted := await pipeline.finish_interrupted_deployments():
            logger.info("Finished %d deployments left unfinished", interrupted)
        runner = DeploymentRunner(pipeline)
        syncing = asyncio.create_task(keep_routes_synced(async_session, caddy))
        # Requests read them from their state, through get_deployment_runner,
        # get_docker_service and get_caddy_service
        yield {"deployment_runner": runner, "docker": docker, "caddy": caddy}

        # Before the Docker and Caddy clients and the database connections close
        await runner.shutdown()
        syncing.cancel()
        await asyncio.gather(syncing, return_exceptions=True)

    await async_engine.dispose()
    await redis.client.aclose()


app = FastAPI(lifespan=lifespan)

app.add_middleware(LoggingMiddleware)
app.add_exception_handler(Exception, answer_unhandled_error)


app.include_router(projects_router, prefix="/projects", tags=["Projects router"])
app.include_router(
    applications_router, prefix="/applications", tags=["Applications router"]
)
app.include_router(
    deployments_router, prefix="/deployments", tags=["Deployments router"]
)
app.include_router(auth_router, prefix="/auth", tags=["Authentication router"])
app.include_router(orgs_router, prefix="/orgs", tags=["Organizations router"])
app.include_router(healtcheck_router, tags=["Healthcheck endpoint router"])
