import logging
import re
import time
import uuid

from fastapi import Request
from fastapi.responses import PlainTextResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.logging_conf.context import request_id_var

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = "X-Request-ID"

# The ids accepted from a client, which repeat on every line of its request
USABLE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")

# The messages that carry the headers of the answer to a request, or to a
# WebSocket's handshake
ANSWER_TYPES = {
    "http.response.start",
    "websocket.accept",
    "websocket.http.response.start",
}


class LoggingMiddleware:
    """Gives each request, a WebSocket's included, an id: the one its X-Request-ID
    header holds, or a new one when that is missing or unusable. The answer
    returns it in the same header, and every line logged meanwhile carries it.
    Logs each answer with an error status, and each error no route handles."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        request_id = Headers(scope=scope).get(REQUEST_ID_HEADER, "")
        if not USABLE_REQUEST_ID.fullmatch(request_id):
            request_id = str(uuid.uuid4())
        # Left set: an unhandled error is answered, and logged by uvicorn, after
        # this returns. uvicorn runs each request in a context of its own
        request_id_var.set(request_id)

        started = time.perf_counter()
        status_code = 0

        async def send_with_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] in ANSWER_TYPES:
                message.setdefault("headers", [])
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
                status_code = message.get("status", 0)
            await send(message)

        def details() -> dict[str, object]:
            duration = round((time.perf_counter() - started) * 1000, 2)
            return {
                # A WebSocket's handshake is a GET request
                "method": scope.get("method", "GET"),
                "path": scope["path"],
                "duration": f"{duration} ms",
            }

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as error:
            logger.exception("Request failed: %s", error, extra=details())
            raise

        if status_code >= 500:
            logger.error(
                "Server error encountered",
                extra={"status_code": status_code, **details()},
            )
        elif status_code >= 400:
            logger.warning(
                "Client error encountered",
                extra={"status_code": status_code, **details()},
            )


async def answer_unhandled_error(
    request: Request, error: Exception
) -> PlainTextResponse:
    """The answer to a request that failed with an error no route handles. It is
    sent from outside the middleware, so it adds the request's id itself."""
    return PlainTextResponse(
        "Internal Server Error",
        status_code=500,
        headers={REQUEST_ID_HEADER: request_id_var.get() or ""},
    )
