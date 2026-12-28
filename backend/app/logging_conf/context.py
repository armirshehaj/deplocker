import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
deployment_id_var: ContextVar[str | None] = ContextVar("deployment_id", default=None)

# The fields that tie a log line to the work it was logged in
CONTEXT_FIELDS = {"request_id": request_id_var, "deployment_id": deployment_id_var}


def add_context(record: logging.LogRecord) -> bool:
    """Gives a log line the ids of the request and the deployment it was logged
    in, leaving out those it has none of. A filter that lets every line pass."""
    for field, variable in CONTEXT_FIELDS.items():
        if (value := variable.get()) is not None:
            setattr(record, field, value)
    return True


@contextmanager
def deployment_context(deployment_id: uuid.UUID) -> Iterator[None]:
    """Has every line logged within it, and in the tasks started there, carry the
    deployment's id."""
    token = deployment_id_var.set(str(deployment_id))
    try:
        yield
    finally:
        deployment_id_var.reset(token)
