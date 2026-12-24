import logging
import logging.handlers
from typing import cast

from pythonjsonlogger.core import RESERVED_ATTRS
from pythonjsonlogger.json import JsonFormatter

from app.core.conf import settings
from app.logging_conf.context import CONTEXT_FIELDS, add_context


class ConsoleFormatter(logging.Formatter):
    """Lines for a developer to read, each ending with the ids it carries."""

    def formatMessage(self, record: logging.LogRecord) -> str:
        ids = [
            f" [{field} {value}]"
            for field in CONTEXT_FIELDS
            if (value := getattr(record, field, None)) is not None
        ]
        return super().formatMessage(record) + "".join(ids)


def drop_query(record: logging.LogRecord) -> bool:
    """Shortens the address in a line of uvicorn's access log to its path: the
    query may hold a confirmation link's token or a sign-in's code. A filter that
    lets every line pass."""
    client, method, address, *rest = cast("tuple[str, ...]", record.args)
    record.args = (client, method, address.partition("?")[0], *rest)
    return True


def setup_logging() -> None:
    """Sends every log line to the console and to app.log, with the ids of the
    request and the deployment it was logged in. app.log holds JSON, and so does
    the console in production."""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    stream_handler = logging.StreamHandler()
    file_handler = logging.handlers.RotatingFileHandler(
        "app/logs/app.log", maxBytes=100 * 1024 * 1024, backupCount=5
    )

    json_formatter = JsonFormatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s",
        # uvicorn's copy of its message with terminal colours
        reserved_attrs=[*RESERVED_ATTRS, "color_message"],
    )
    console_formatter = ConsoleFormatter(
        "%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    stream_handler.setFormatter(
        json_formatter if settings.ENVIRONMENT == "production" else console_formatter
    )
    file_handler.setFormatter(json_formatter)

    for handler in (stream_handler, file_handler):
        handler.addFilter(add_context)
        root_logger.addHandler(handler)

    # uvicorn prints its lines, one per request among them, in a format of its
    # own, unless they reach the handlers above
    for name in ("uvicorn", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").addFilter(drop_query)

    # Under uvicorn --reload, watchfiles logs each change it detects at INFO, those
    # in app/logs/ included, so every such line would trigger another
    logging.getLogger("watchfiles").setLevel(logging.WARNING)

    # httpx logs each request at INFO, and the route sync sends Caddy one every few
    # seconds
    logging.getLogger("httpx").setLevel(logging.WARNING)
