"""Request and response bodies of the merge request review endpoints."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class AddressMrCommentsRequest(BaseModel):
    """Body for ``address-mr-comments``. No identity field: the human is the ``X-Actor-Id``."""

    thread_ids: list[str] | None = Field(
        default=None,
        max_length=30,
        description="Only these discussion ids; omitted: every open, unanswered thread.",
    )
    adopt_commits: bool = Field(
        default=False,
        description="Approve building on commits people pushed to the factory's branch.",
    )
    comment: str | None = Field(default=None, max_length=10_000)


class AddressMrCommentsResponse(BaseModel):
    workflow_id: uuid.UUID
    current_state: str
    revision_round: int
    thread_ids: list[str]
    approval_id: uuid.UUID
    granted_iterations: int
    adopted_head_sha: str | None = None


class MrThreadInfo(BaseModel):
    discussion_id: str
    author: str
    file_path: str | None = None
    line: int | None = None
    body: str
    status: str
    resolved: bool
    round: int
    addressed_sha: str | None = None


class MrStatusResponse(BaseModel):
    """What the last sync stored about a workflow's Draft MR."""

    workflow_id: uuid.UUID
    synced: bool
    mr_iid: int | None = None
    mr_state: str | None = None
    pipeline_status: str | None = None
    last_synced_at: datetime | None = None
    last_error: str | None = None
    revision_rounds: int = 0
    pending_commits: int = 0
    diverged: bool = False
    revise_requested_by: str | None = None
    threads: list[MrThreadInfo] = Field(default_factory=list)


class SyncMrResponse(BaseModel):
    outcome: str
    detail: str | None = None
    status: MrStatusResponse
