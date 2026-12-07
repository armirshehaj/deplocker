from fastapi import Request

from app.services.deployment_runner import DeploymentRunner


def get_deployment_runner(request: Request) -> DeploymentRunner:
    """The API's deployment runner, which its lifespan creates."""
    runner: DeploymentRunner = request.state.deployment_runner
    return runner
