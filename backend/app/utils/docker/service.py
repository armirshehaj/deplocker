from fastapi import Request

from app.services.docker import DockerService


def get_docker_service(request: Request) -> DockerService:
    """The API's Docker service, which its lifespan creates."""
    docker: DockerService = request.state.docker
    return docker
