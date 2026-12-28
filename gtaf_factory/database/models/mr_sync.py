"""What the factory knows about a Draft MR after opening it (``orchestrator.merge_request.lifecycle``).

``MrSyncState`` is one row per workflow: the watermark of the review notes already read, the branch
heads (the factory's last pushed commit and what GitLab has now), commits a person pushed that wait
for an explicit adoption, the trigger notes already used, and how many revision rounds ran.
``MrFeedbackThread`` is one row per human review discussion on that MR. Neither table holds a
credential; thread text is scrubbed of secrets and capped before it is stored.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base

#: ``MrFeedbackThread.status`` values.
THREAD_SEEN = "seen"  # read, not acted on
THREAD_ADDRESSED = "addressed"  # a revision round pushed a commit for it
THREAD_NEEDS_HUMAN = "needs_human"  # a round could not handle it; a person must
THREAD_IGNORED = "ignored"  # not from a person who may steer the factory (or a bot / system note)


class MrSyncState(Base):
    __tablename__ = "mr_sync_state"

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), primary_key=True
    )
    mr_iid: Mapped[int] = mapped_column(Integer, nullable=False)
    mr_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_seen_note_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_synced_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    # The commit the factory last pushed to the branch, and the branch head GitLab reports now.
    factory_head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    remote_head_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    pipeline_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # [{"sha": ..., "author": ..., "title": ...}] pushed by people on top of ``factory_head_sha``.
    pending_adoption: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list)
    # The branch no longer descends from ``factory_head_sha`` (force-push or rebase).
    diverged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Ids of ``/factory revise`` notes already used: a trigger starts exactly one round.
    consumed_trigger_note_ids: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, default=list
    )
    # A ``/factory revise`` note from a project member that no round has used yet:
    # {"note_id": int, "author": str}. Taking it starts nothing by itself; a person confirms.
    pending_revise: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    revision_rounds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class MrFeedbackThread(Base):
    __tablename__ = "mr_feedback_threads"
    __table_args__ = (
        UniqueConstraint("workflow_id", "discussion_id", name="uq_mr_feedback_threads_discussion"),
    )

    thread_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, index=True
    )
    discussion_id: Mapped[str] = mapped_column(String(64), nullable=False)
    first_note_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # The newest note by an allowed person: a newer one reopens a thread a round had answered.
    last_human_note_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author: Mapped[str] = mapped_column(String(255), nullable=False)
    file_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # Resolved on GitLab by a person: nothing left to do.
    resolved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=THREAD_SEEN)
    # The revision round that handled it (0: none yet), and the commit that answered it.
    round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    addressed_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
