from app.core.conf import settings

# Where docker-compose.yml publishes Caddy, which serves the deployed
# applications, on a developer's machine
DEVELOPMENT_PORT = 8082


def application_url(domain: str) -> str:
    """The address a browser opens to reach the application served on `domain`."""
    if settings.ENVIRONMENT == "production":
        return f"https://{domain}"
    return f"http://{domain}:{DEVELOPMENT_PORT}"
