import os

import aiodocker


def docker_client() -> aiodocker.Docker:
    """A client of the Docker daemon at DOCKER_HOST, else at the socket
    docker-compose.yml mounts from the host. Open it with `async with`, on the
    event loop that uses it."""
    return aiodocker.Docker(
        url=os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
    )
