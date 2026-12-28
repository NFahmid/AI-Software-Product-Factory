"""``POST /webhooks/gitlab``: GitLab tells the factory that a merge request moved.

It only triggers a sync (the same read-only one as ``factory mr sync``): the body is never
believed beyond finding which merge request to look at, and what the sync stores comes from GitLab's
API, read with the factory's own token. The caller proves itself with the shared secret GitLab
sends in ``X-Gitlab-Token`` (compared in constant time). With no secret configured the endpoint
refuses everything. The timer (``MR_SYNC_INTERVAL_SECONDS``) stays the fallback: webhooks can be
missed.
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel

from gtaf_factory.database.config import settings
from gtaf_factory.database.session import SessionLocal
from gtaf_factory.orchestrator.merge_request.poller import run_sync_once, sync_matching

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

MAX_BODY_BYTES = 1_000_000
#: The event kinds that can change what a sync would find.
EVENTS = frozenset({"merge_request", "note", "push"})


class WebhookResponse(BaseModel):
    accepted: bool
    event: str | None = None
    synced: int = 0


def _iid(payload: dict[str, Any]) -> int | None:
    """The merge request iid an event is about (None: it is not about one merge request)."""
    kind = payload.get("object_kind")
    if kind == "merge_request":
        raw = (payload.get("object_attributes") or {}).get("iid")
    elif kind == "note" and (payload.get("object_attributes") or {}).get("noteable_type") == (
        "MergeRequest"
    ):
        raw = (payload.get("merge_request") or {}).get("iid")
    else:
        return None
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None


@router.post(
    "/gitlab",
    response_model=WebhookResponse,
    summary="GitLab webhook: merge request, note and push events trigger a read-only sync",
    responses={
        403: {"description": "No secret configured, or the token does not match"},
        413: {"description": "Body too large"},
        422: {"description": "Not a JSON object"},
    },
)
async def gitlab_webhook(
    request: Request, x_gitlab_token: str | None = Header(default=None)
) -> WebhookResponse:
    secret = settings.gitlab_webhook_secret.get_secret_value()
    if not secret or not hmac.compare_digest(x_gitlab_token or "", secret):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="webhook not allowed")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="too large"
        )
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="the body must be a JSON object")
    event = payload.get("object_kind")
    if event not in EVENTS:
        return WebhookResponse(accepted=False, event=str(event)[:40] if event else None)
    iid = _iid(payload)
    from starlette.concurrency import run_in_threadpool

    if iid is not None:
        results = await run_in_threadpool(sync_matching, SessionLocal, iid)
    else:  # a push names a branch, not an MR: look at every waiting MR once
        results = await run_in_threadpool(run_sync_once, SessionLocal)
    return WebhookResponse(accepted=True, event=event, synced=len(results))
