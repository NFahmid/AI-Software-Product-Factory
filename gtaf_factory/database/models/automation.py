"""ORM models of full automation: the switch, who turned it on, and the backlog tasks it ran.

* ``AutomationState`` is one row (``id`` 1): whether full automation is on, the session in force,
  the limits a person set in the menu, and the automation service's heartbeat. It lives in the
  database (not in a person's CLI config) because the service and every person at the menu must
  see the same switch.
* ``AutomationSession`` is one stretch of "automation on": who turned it on and off, when, and the
  limits in force. Every automatic decision names its session, so each one can be traced back to
  the person on whose behalf it was taken.
* ``AutomationTask`` is one ClickUp backlog task the service took: the workflow it became, where it
  stands, and the service's lease on it (claimed with ``FOR UPDATE SKIP LOCKED``, kept alive by a
  heartbeat, released when the service stops; the same pattern as ``self_improve_jobs``).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class AutomationTaskState(enum.StrEnum):
    QUEUED = "QUEUED"  # claimed from ClickUp, the workflow not created yet
    RUNNING = "RUNNING"  # the service is driving its workflow
    WAITING_RETRY = "WAITING_RETRY"  # paused on a temporary failure; retried at ``retry_at``
    MR_READY = "MR_READY"  # a Draft MR is open; people review it in GitLab
    FAILED = "FAILED"  # a limit was reached or it could not be done; the next task was taken
    DONE = "DONE"  # the MR was merged
    CLOSED = "CLOSED"  # the MR was closed without merging, or the workflow was cancelled
    DRY_RUN = "DRY_RUN"  # a dry run reached the push and stopped there, as planned


#: The states in which the service still works on a task.
OPEN_TASK_STATES = (
    AutomationTaskState.QUEUED.value,
    AutomationTaskState.RUNNING.value,
    AutomationTaskState.WAITING_RETRY.value,
)


class AutomationState(Base):
    __tablename__ = "automation_state"
    __table_args__ = (CheckConstraint("id = 1", name="ck_automation_state_single_row"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("automation_sessions.session_id"), nullable=True
    )
    #: Limits a person set in the menu; missing keys take the settings' defaults.
    limits: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    limits_updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    runner_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    runner_heartbeat_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    #: What the service is doing, in a few words ("idle", "running task ...", "daily budget").
    runner_status: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AutomationSession(Base):
    __tablename__ = "automation_sessions"

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    enabled_by: Mapped[str] = mapped_column(String(255), nullable=False)
    enabled_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    disabled_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    disabled_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    #: Why it was turned off ("by a person", "fail-safe: 3 failed tasks in a row", ...).
    disabled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The limits in force when it was turned on.
    limits_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class AutomationTask(Base):
    __tablename__ = "automation_tasks"
    __table_args__ = (
        # One open task per ClickUp task: a task moved back to "ready" after it failed or closed
        # becomes a new row (a new workflow), never a second open one.
        Index(
            "uq_automation_tasks_open",
            "clickup_task_id",
            unique=True,
            postgresql_where=text("state IN ('QUEUED', 'RUNNING', 'WAITING_RETRY')"),
        ),
    )

    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    clickup_task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    clickup_list_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    repo_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("repo_connections.connection_id"), nullable=True
    )
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        # A deleted workflow leaves the task's record (what was taken from ClickUp), unlinked.
        UUID(as_uuid=True),
        ForeignKey("workflows.workflow_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("automation_sessions.session_id"), nullable=False
    )
    state: Mapped[str] = mapped_column(
        String(16), nullable=False, default=AutomationTaskState.QUEUED.value, index=True
    )
    #: Temporary-failure retries used so far, and when the next one is due.
    retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: What the factory reported back on the ClickUp task (to say it once).
    reported_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


__all__ = [
    "OPEN_TASK_STATES",
    "AutomationSession",
    "AutomationState",
    "AutomationTask",
    "AutomationTaskState",
]
