"""FastAPI application entrypoint.

Per docs/architecture.md §1.9, this stays a thin control layer: HTTP
routing, request validation, and delegation to the orchestrator. Workflow
control endpoints (POST /workflows, approve/reject/resume, audit) live in
api/routes/workflows.py.
"""

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy import text
from starlette.exceptions import HTTPException as StarletteHTTPException

from gtaf_factory.api.errors import (
    http_exception_handler,
    unhandled_exception_handler,
    validation_exception_handler,
)
from gtaf_factory.api.policy import startup_policy_check
from gtaf_factory.api.routes.traceability import router as traceability_router
from gtaf_factory.api.routes.webhooks import router as webhooks_router
from gtaf_factory.api.routes.workflows import router as workflows_router
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.session import SessionLocal
from gtaf_factory.factory_common.logging_setup import (
    configure_logging,
    log_context,
    new_correlation_id,
)
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.config_check import require_valid_configuration
from gtaf_factory.orchestrator.network import install_network_monitor

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Load the security policy and run the offline self-check before serving.

    Fail closed: an invalid policy (``PolicyLoadError``) or a failing self-check
    (``SelfCheckFailed``, e.g. production credentials in the environment) stops
    the application from starting.
    """
    configure_logging(default_settings.log_level)
    for problem in require_valid_configuration("api"):  # raises on any error, naming the setting
        logger.warning("configuration: %s", problem)
    install_network_monitor()
    engine = startup_policy_check()
    app.state.policy_engine = engine
    logger.info("Security policy loaded (sha256 %s)", engine.policy_hash)
    poller = _start_mr_poller()
    try:
        yield
    finally:
        if poller is not None:
            poller.cancel()


def _start_mr_poller() -> "asyncio.Task[None] | None":
    """The optional timer that keeps waiting Draft MRs in step with GitLab (off by default)."""
    from gtaf_factory.orchestrator.merge_request.poller import effective_interval, poll_forever

    interval = effective_interval(default_settings.mr_sync_interval_seconds)
    if interval == 0:
        return None
    logger.info("Reading GitLab for waiting Draft MRs every %d s", interval)
    return asyncio.create_task(poll_forever(SessionLocal, interval))


app = FastAPI(
    title="AI Software Factory API",
    description="Control layer for the AI Software Factory workflow.",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(workflows_router)
app.include_router(traceability_router)
app.include_router(webhooks_router)


_CORRELATION_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_WORKFLOW_PATH_RE = re.compile(r"^/workflows/([0-9a-fA-F-]{36})(?:/|$)")


@app.middleware("http")
async def correlate_requests(request: Request, call_next: Callable[[Request], Awaitable[Response]]):
    """One correlation id per request (the caller's ``X-Request-ID`` when it is sane), the
    workflow of the URL, one structured access line, and the id echoed back."""
    supplied = request.headers.get("x-request-id", "")
    correlation_id = supplied if _CORRELATION_ID_RE.fullmatch(supplied) else new_correlation_id()
    match = _WORKFLOW_PATH_RE.match(request.url.path)
    started = time.monotonic()
    with log_context(workflow_id=match.group(1) if match else None, correlation_id=correlation_id):
        response = await call_next(request)
        logger.info(
            "%s %s -> %d (%d ms)",
            request.method,
            request.url.path,
            response.status_code,
            (time.monotonic() - started) * 1000,
        )
    response.headers["X-Request-ID"] = correlation_id
    return response


app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
app.add_exception_handler(Exception, unhandled_exception_handler)


@app.get("/health")
def health() -> dict:
    """Liveness check — does not touch the database."""
    return {"status": "ok"}


@app.get("/health/db")
def health_db() -> dict:
    """Readiness check — confirms the configured PostgreSQL database is reachable."""
    db = SessionLocal()
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "database": "reachable"}
    finally:
        db.close()
