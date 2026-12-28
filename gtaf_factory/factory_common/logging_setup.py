"""One logging format for the whole system: JSON lines that say which workflow, stage and request.

Every record is written as one JSON object per line with the same keys::

    {"ts": ..., "level": ..., "logger": ..., "message": ..., "workflow_id": ..., "stage": ...,
     "correlation_id": ..., "exception": ...}

``workflow_id``, ``stage`` and ``correlation_id`` come from context variables, so a log call needs
no extra arguments to carry them: the API middleware sets the correlation id (the caller's
``X-Request-ID`` or a new one) and the workflow id of the URL for each request, and the stage entry
points (``in_stage``) set the workflow and the stage for the duration of the stage. A value that
is not known is ``null``.

Levels, as used throughout the code:

* ``INFO``: normal progress (a stage started or finished, a request handled);
* ``WARNING``: something went wrong that the system handled and recorded (a classified failure, a
  retry, a refused request, a leftover cleaned up);
* ``ERROR``: something went wrong that the system could not handle or record (an unexpected
  exception), always with its exception text.

Secrets: the handler redacts every record it writes (``RedactingFilter``), whichever logger it came
from, the exception text included.
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import json
import logging
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, TypeVar

from gtaf_factory.factory_common.redaction import RedactingFilter, redact

_workflow_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "workflow_id", default=None
)
_stage: contextvars.ContextVar[str | None] = contextvars.ContextVar("stage", default=None)
_correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)

F = TypeVar("F", bound=Callable[..., Any])
HANDLER_NAME = "factory-structured"
LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:16]


def set_correlation_id(value: str | None = None) -> str:
    """Give this whole process (or thread) a correlation id; returns it. For a command-line run,
    where there is no request to scope it to."""
    correlation_id = value or new_correlation_id()
    _correlation_id.set(correlation_id)
    return correlation_id


def current_context() -> dict[str, str | None]:
    return {
        "workflow_id": _workflow_id.get(),
        "stage": _stage.get(),
        "correlation_id": _correlation_id.get(),
    }


@contextmanager
def log_context(
    *,
    workflow_id: object | None = None,
    stage: str | None = None,
    correlation_id: str | None = None,
) -> Iterator[None]:
    """Set the given fields for the duration of the block; the others stay as they are."""
    tokens: list[tuple[contextvars.ContextVar[str | None], contextvars.Token[str | None]]] = []
    for var, value in (
        (_workflow_id, None if workflow_id is None else str(workflow_id)),
        (_stage, stage),
        (_correlation_id, correlation_id),
    ):
        if value is not None:
            tokens.append((var, var.set(value)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def in_stage(stage: str) -> Callable[[F], F]:
    """Run the decorated function (a service or step method taking a workflow id) in a stage.

    The workflow id is found among the arguments: the ``workflow_id`` keyword, or the first
    ``uuid.UUID`` positional argument.
    """

    def decorate(function: F) -> F:
        signature = inspect.signature(function)

        @functools.wraps(function)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            workflow_id: object | None = kwargs.get("workflow_id")
            if workflow_id is None:
                workflow_id = next((a for a in args if isinstance(a, uuid.UUID)), None)
            if workflow_id is None and "workflow_id" in signature.parameters:
                try:
                    workflow_id = signature.bind_partial(*args, **kwargs).arguments.get(
                        "workflow_id"
                    )
                except TypeError:
                    workflow_id = None
            with log_context(workflow_id=workflow_id, stage=stage):
                return function(*args, **kwargs)

        return wrapper  # type: ignore[return-value]

    return decorate


class _ContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in current_context().items():
            setattr(record, key, value)
        return True


class StructuredFormatter(logging.Formatter):
    """One JSON object per record, with the same keys every time."""

    def format(self, record: logging.LogRecord) -> str:
        exception = None
        if record.exc_text:  # already rendered (and redacted) by a RedactingFilter
            exception = redact(record.exc_text)
        elif record.exc_info:
            exception = redact(self.formatException(record.exc_info))
        body = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
            "workflow_id": getattr(record, "workflow_id", None),
            "stage": getattr(record, "stage", None),
            "correlation_id": getattr(record, "correlation_id", None),
            "exception": exception,
        }
        return json.dumps(body, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", *, stream: Any = None) -> logging.Handler:
    """Install the structured handler on the root logger (once; calling again re-uses it).

    Returns the handler, so a test can read what it wrote.
    """
    level = level.upper()
    if level not in LEVELS:
        raise ValueError(f"LOG_LEVEL must be one of {', '.join(LEVELS)}")
    root = logging.getLogger()
    for existing in root.handlers:
        if existing.get_name() == HANDLER_NAME:
            existing.setLevel(level)
            root.setLevel(level)
            return existing
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.set_name(HANDLER_NAME)
    handler.addFilter(_ContextFilter())
    handler.addFilter(RedactingFilter())  # a handler filter sees every logger's records
    handler.setFormatter(StructuredFormatter())
    handler.setLevel(level)
    root.addHandler(handler)
    root.setLevel(level)
    return handler
