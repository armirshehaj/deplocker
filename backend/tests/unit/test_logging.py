import json
import os
import subprocess
import sys

# Logs as uvicorn, a route and a failure do, in a process of its own: the setup
# holds for the whole process
LOGS_LINES = """
import logging
import uvicorn
uvicorn.Config("app.main:app")

from app.logging_conf.context import deployment_context, request_id_var
from app.logging_conf.setup import setup_logging
setup_logging()

logging.getLogger("uvicorn.error").info("Started", extra={"color_message": "\\x1b[1mStarted"})
request_id_var.set("request-1")
logging.getLogger("uvicorn.access").info(
    '%s - "%s %s HTTP/%s" %d', "127.0.0.1", "GET", "/health?token=secret", "1.1", 200
)
import uuid
with deployment_context(uuid.UUID(int=7)):
    try:
        raise RuntimeError("The disk is full")
    except RuntimeError:
        logging.getLogger("app").exception("Deployment failed", extra={"path": "/x"})
"""

DEPLOYMENT_ID = "00000000-0000-0000-0000-000000000007"


def console_output(environment: str) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-c", LOGS_LINES],
        env={**os.environ, "ENVIRONMENT": environment},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ""
    return result.stderr.splitlines()


def test_the_console_holds_json_in_production() -> None:
    started, access, failure = map(json.loads, console_output("production"))

    assert started["message"] == "Started"
    # Only the fields the line has
    assert started.keys() == {"asctime", "levelname", "name", "message"}

    # Without the query, which may hold a secret
    assert access["message"] == '127.0.0.1 - "GET /health HTTP/1.1" 200'
    assert access["request_id"] == "request-1"
    assert "deployment_id" not in access

    assert failure["request_id"] == "request-1"
    assert failure["deployment_id"] == DEPLOYMENT_ID
    assert failure["path"] == "/x"
    # The whole traceback, on the same line
    assert "RuntimeError: The disk is full" in failure["exc_info"]


def test_the_console_holds_plain_lines_in_development() -> None:
    started, access, failure, *traceback = console_output("dev")

    assert started.endswith(" - INFO - Started")
    assert access.endswith('"GET /health HTTP/1.1" 200 [request_id request-1]')
    assert failure.endswith(
        f" - ERROR - Deployment failed [request_id request-1]"
        f" [deployment_id {DEPLOYMENT_ID}]"
    )
    assert traceback[-1] == "RuntimeError: The disk is full"
