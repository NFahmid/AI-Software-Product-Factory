"""Watching a running stage from a second database session.

The services commit at each phase boundary (the engineering run after every phase), so a separate
session sees the workflow move. ``poll`` is one read: the workflow's state, its place in the
correction loop and the engineering run's phases. ``WorkflowWatcher`` calls it about once a second
on a daemon thread; tests call ``poll`` directly.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli.phases import PhaseStatus, current_run_events, phase_statuses
from gtaf_factory.cli.ui.tracker import ORDER, stage_of_state
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.state_machine.intervention import allowed_iterations
from gtaf_factory.policy_engine import PolicyEngine

POLL_SECONDS = 1.0
EVENT_TYPES = (
    AuditEventType.TOOL_INVOCATION,
    AuditEventType.BRANCH_CREATED,
    AuditEventType.TEST_EXECUTED,
    AuditEventType.CODE_GENERATION,
    AuditEventType.CODE_GENERATED,
)
RECENT_EVENTS = 300


@dataclass(frozen=True)
class Snapshot:
    state: WorkflowState
    loop_position: int  # the engineering iteration the loop is on (1-based)
    allowed: int  # how many engineering runs the workflow may have in all
    phases: list[PhaseStatus] = field(default_factory=list)
    #: For a FAILED workflow: the pipeline stage its failure was recorded at (else None).
    failed_stage: str | None = None


def _failed_stage(db: Session, workflow_id: uuid.UUID) -> str | None:
    """The stage the newest recorded failure belongs to: the step the failure names, else the stage
    the workflow was in when it failed. None when no failure was recorded."""
    row = db.scalars(
        select(Checkpoint)
        .where(Checkpoint.workflow_id == workflow_id, Checkpoint.status == CheckpointStatus.FAILED)
        .order_by(Checkpoint.created_at.desc())
    ).first()
    if row is None:
        return None
    step = str((row.orchestrator_context or {}).get("step") or "")
    return step if step in ORDER else stage_of_state(row.state)


def poll(db: Session, workflow_id: uuid.UUID, policy: PolicyEngine | None = None) -> Snapshot:
    db.expire_all()  # this session may have read before: always see what others committed
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise LookupError(f"No workflow {workflow_id}.")
    base = (policy or default_policy()).review_loop().max_engineering_iterations
    rows = list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workflow_id == workflow_id, AuditEvent.event_type.in_(EVENT_TYPES))
            .order_by(AuditEvent.sequence.desc())
            .limit(RECENT_EVENTS)
        )
    )
    named = [
        (str(meta["event"]), str(meta["run_id"]) if meta.get("run_id") else None)
        for meta in (r.event_metadata or {} for r in reversed(rows))
        if meta.get("event")
    ]
    events = current_run_events(named)
    failed_stage = (
        _failed_stage(db, workflow_id) if workflow.current_state is WorkflowState.FAILED else None
    )
    return Snapshot(
        state=workflow.current_state,
        loop_position=workflow.iteration_count + 1,
        allowed=allowed_iterations(workflow, base),
        phases=phase_statuses(events, started=bool(events)),
        failed_stage=failed_stage,
    )


class WorkflowWatcher:
    def __init__(
        self,
        workflow_id: uuid.UUID,
        session: Callable[[], AbstractContextManager[Session]],
        on_snapshot: Callable[[Snapshot], None],
        policy: PolicyEngine | None = None,
        interval: float = POLL_SECONDS,
    ) -> None:
        self._workflow_id = workflow_id
        self._session = session
        self._on_snapshot = on_snapshot
        self._policy = policy
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                with self._session() as db:
                    self._on_snapshot(poll(db, self._workflow_id, self._policy))
            except Exception:  # noqa: BLE001 - a blip must not end the watch; the next poll retries
                pass
            self._stop.wait(self._interval)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="workflow-watcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
