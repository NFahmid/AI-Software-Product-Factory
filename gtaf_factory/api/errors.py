"""The uniform error body of the control API (FR-19).

Every error response keeps FastAPI's ``detail`` (existing clients read it) and adds::

    "error": {"category": ..., "message": ..., "workflow_id": ..., "state": ...}

``category`` uses the names the rest of the system already uses (the retry-policy and review
vocabularies); ``workflow_id`` comes from the URL and ``state`` is the workflow's current state read
from the database, both ``null`` when there is no workflow. No stack trace and no internal detail is
ever part of the body: the message is the route's own, already redacted, text.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.database.session import get_db
from gtaf_factory.factory_common.redaction import get_logger, scrub, scrub_obj

logger = get_logger(__name__)

_CATEGORY_BY_STATUS = {
    400: "INVALID_INPUT",
    401: "POLICY_VIOLATION",  # an identity is required by the approval policy
    403: "POLICY_VIOLATION",
    404: "INVALID_INPUT",  # the id in the request names nothing
    405: "INVALID_INPUT",
    409: "INVALID_WORKFLOW_STATE",
    413: "INVALID_INPUT",
    422: "INVALID_INPUT",
    429: "RATE_LIMITED",
    502: "LLM_API_ERROR",
    504: "TIMEOUT",
}

#: HTTP status of an agent run that failed for this category.
STATUS_BY_AGENT_CATEGORY = {
    "SCHEMA_VALIDATION": 422,
    "RATE_LIMITED": 429,
    "TIMEOUT": 504,
    "LLM_API_ERROR": 502,
}


class ApiError(HTTPException):
    """An ``HTTPException`` that names its FR-19 category."""

    def __init__(self, status_code: int, detail: str, *, category: str) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.category = category


def agent_failure(exc: Exception, detail: str) -> ApiError:
    """The API error for a PM / Design run that ended in FAILED."""
    category = str(getattr(exc, "category", "SCHEMA_VALIDATION"))
    return ApiError(STATUS_BY_AGENT_CATEGORY.get(category, 422), detail, category=category)


def _workflow_state(request: Request, workflow_id: uuid.UUID) -> str | None:
    """The workflow's current state, through the same session provider the routes use.

    The provider is a generator (``get_db``) or, in a test override, may hand back a session that
    belongs to someone else: only a session this function opened is ever closed.
    """
    provider = request.app.dependency_overrides.get(get_db, get_db)
    provided: Any = provider()
    generator: Any = None
    try:
        if isinstance(provided, Session):
            db = provided
        else:
            generator = provided
            db = next(generator)
        workflow = db.get(Workflow, workflow_id)
        if workflow is None:
            return None
        db.refresh(workflow)
        return str(workflow.current_state)
    except Exception:  # an error body must never fail because the state could not be read
        return None
    finally:
        if generator is not None:
            generator.close()


def error_body(
    request: Request, status_code: int, detail: Any, category: str | None = None
) -> dict[str, Any]:
    raw_id = request.path_params.get("workflow_id")
    workflow_id: uuid.UUID | None = None
    try:
        workflow_id = uuid.UUID(str(raw_id)) if raw_id is not None else None
    except ValueError:
        workflow_id = None
    message = detail if isinstance(detail, str) else _summarise(detail)
    return {
        "category": category or _CATEGORY_BY_STATUS.get(status_code, "UNKNOWN"),
        "message": scrub(message),
        "workflow_id": str(workflow_id) if workflow_id else None,
        "state": _workflow_state(request, workflow_id) if workflow_id else None,
    }


def _summarise(detail: Any) -> str:
    if isinstance(detail, list):
        parts = []
        for item in detail[:5]:
            if isinstance(item, dict):
                where = ".".join(str(p) for p in item.get("loc", ()) if p != "body")
                parts.append(f"{where}: {item.get('msg', 'invalid')}".strip(": "))
        more = f" (+{len(detail) - 5} more)" if len(detail) > 5 else ""
        return "; ".join(parts) + more if parts else "invalid request"
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("rule_id") or "request refused")
    return str(detail)


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    category = getattr(exc, "category", None)
    body = {
        "detail": scrub_obj(exc.detail),
        "error": error_body(request, exc.status_code, exc.detail, category),
    }
    return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # ``include_url`` / ``input`` are left out: the body of a refused request is not echoed back.
    detail = [
        {"type": e.get("type"), "loc": list(e.get("loc", ())), "msg": e.get("msg")}
        for e in exc.errors()
    ]
    body = {"detail": detail, "error": error_body(request, 422, detail, "INVALID_INPUT")}
    return JSONResponse(status_code=422, content=body)


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Last-resort 500: never leaks a stack trace or a database error to the client."""
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    body = {
        "detail": "Internal server error.",
        "error": error_body(request, 500, "Internal server error.", "UNKNOWN"),
    }
    return JSONResponse(status_code=500, content=body)
