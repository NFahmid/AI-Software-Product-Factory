"""Deleting a workflow for good: what it owns, what stays, and the ordered delete.

A workflow owns its stories, designs and other artefacts, the runs of its agents, its approvals,
its audit trail, its checkpoints, the saved versions of its local copy, the files attached to its
request, and what self-improvement recorded about it (evaluation jobs, a person's verdicts and
findings). None of those tables deletes by itself when a workflow goes (the foreign keys have no
cascade), so they are removed here, in the order that satisfies the references: artefacts first
(they point at the runs that made them), then the runs, then the rest, then the workflow.

What deliberately stays:

* repository profiles and stack proposals (they are shared by commit and keep a nullable link to
  the workflow that made them, which the database sets to NULL);
* the local copy itself (only this workflow's version of it goes);
* self-improvement proposals and findings of other workflows, also those written with this
  workflow's findings as input: they simply have one source fewer;
* everything outside the database: the GitLab branch and Draft MR, the folders of a local copy,
  Docker images. The deletion plan names the branch and MR so they can be closed in GitLab.

Not committed here (the caller commits), like the other services. The audit rows of the workflow go
with it, and an audit row cannot outlive the workflow it belongs to, so the deletion itself is
written to the application log (who, what, how much).

A workflow whose agents may still be running (a ``*_RUNNING`` state touched within the last hour,
the same window the resume logic uses to presume a run dead), or that is being evaluated by
self-improvement (a RUNNING job that gave a sign of life within the worker's stale limit), is
refused unless the caller says to go on (``force``): deleting rows under a live run makes that run
fail.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.approval import Approval
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint
from gtaf_factory.database.models.local_copy import LocalCopyVersion
from gtaf_factory.database.models.mr_sync import MrFeedbackThread, MrSyncState
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.database.models.self_improve_job import (
    SelfImproveJob,
    SelfImproveJobStatus,
    SelfImproveVerdict,
)
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.models.workflow_attachment import WorkflowAttachment
from gtaf_factory.factory_common.redaction import get_logger, scrub
from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings

logger = get_logger(__name__)

#: States in which an agent of the workflow may be running right now.
RUNNING_STATES = frozenset(
    {
        WorkflowState.PM_RUNNING,
        WorkflowState.DESIGN_RUNNING,
        WorkflowState.ENGINEERING_RUNNING,
        WorkflowState.CI_RUNNING,
        WorkflowState.REVIEW_RUNNING,
    }
)
#: A running state touched more recently than this may still be alive (as in the resume logic).
RECENT_ACTIVITY_SECONDS = 3600

#: What a workflow owns, as ``(key, label shown to a person)``, in the order they are listed and
#: deleted.
OWNED = (
    ("artefacts", "stories, designs, review reports and other artefacts"),
    ("agent_executions", "runs of its agents"),
    ("approvals", "your approvals and rejections"),
    ("audit_events", "audit trail entries"),
    ("checkpoints", "checkpoints"),
    ("local_copy_versions", "saved versions of its local copy"),
    ("attachments", "files attached to its request"),
    ("self_improve_jobs", "self-improvement evaluation jobs"),
    ("self_improve_verdicts", "verdicts on its evaluations"),
    ("self_improve_findings", "self-improvement findings"),
    ("mr_feedback_threads", "merge request review comments it stored"),
    ("mr_sync_state", "what it knows about its merge request on GitLab"),
)


class WorkflowNotFoundError(LookupError):
    """There is no workflow with that id (it may have been deleted from another window)."""


class WorkflowMayStillBeRunningError(RuntimeError):
    """Something is still working on the workflow: it is in a running state and was active within
    the last hour, or its evaluation is in progress."""


@dataclass(frozen=True)
class DeletionPlan:
    """What deleting one workflow would remove and what it would leave."""

    workflow_id: uuid.UUID
    name: str
    state: WorkflowState
    updated_at: datetime
    seconds_since_activity: float
    #: ``key -> how many rows`` for every entry of ``OWNED`` (zero included).
    counts: dict[str, int]
    #: What its agent runs cost; this is what leaves the cost report. None: no run recorded a cost.
    spend_usd: Decimal | None
    #: The GitLab branch and the Draft MR it produced, when the audit trail recorded them.
    branch: str | None
    merge_request_iid: int | None
    merge_request_url: str | None
    #: A self-improvement evaluation of it is in progress.
    evaluation_running: bool

    @property
    def may_still_be_running(self) -> bool:
        return (
            self.state in RUNNING_STATES and self.seconds_since_activity < RECENT_ACTIVITY_SECONDS
        )

    @property
    def total_rows(self) -> int:
        return sum(self.counts.values())


@dataclass(frozen=True)
class DeletionResult:
    workflow_id: uuid.UUID
    name: str
    counts: dict[str, int]


_MODELS = {
    "artefacts": Artefact,
    "agent_executions": AgentExecution,
    "approvals": Approval,
    "audit_events": AuditEvent,
    "checkpoints": Checkpoint,
    "local_copy_versions": LocalCopyVersion,
    "attachments": WorkflowAttachment,
    "self_improve_jobs": SelfImproveJob,
    "self_improve_verdicts": SelfImproveVerdict,
    "self_improve_findings": SelfImproveFinding,
    "mr_feedback_threads": MrFeedbackThread,
    "mr_sync_state": MrSyncState,
}
#: The models of ``OWNED``, in delete order. Every table that points at a workflow and has no rule
#: of its own for the delete belongs here.
OWNED_MODELS: tuple[type[Any], ...] = tuple(_MODELS[key] for key, _ in OWNED)


def _count(db: Session, model: Any, workflow_id: uuid.UUID) -> int:
    return int(
        db.scalar(select(func.count()).select_from(model).where(model.workflow_id == workflow_id))
        or 0
    )


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def evaluation_running(db: Session, workflow_id: uuid.UUID, *, now: datetime | None = None) -> bool:
    """Whether a self-improvement job of the workflow is being worked on right now.

    A job that stopped giving a sign of life longer ago than the worker's stale limit is presumed
    dead, as the worker itself presumes when it queues such a job again.
    """
    current = _aware(now) if now is not None else datetime.now(UTC)
    stale_after = load_self_improve_settings().self_improve_stale_after_s
    alive_since = current - timedelta(seconds=stale_after)
    found = db.scalar(
        select(SelfImproveJob.job_id)
        .where(
            SelfImproveJob.workflow_id == workflow_id,
            SelfImproveJob.status == SelfImproveJobStatus.RUNNING.value,
            or_(
                SelfImproveJob.heartbeat_at.is_(None),
                SelfImproveJob.heartbeat_at >= alive_since,
            ),
        )
        .limit(1)
    )
    return found is not None


def plan_deletion(
    db: Session, workflow_id: uuid.UUID, *, now: datetime | None = None
) -> DeletionPlan:
    """What deleting ``workflow_id`` would do. Changes nothing."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise WorkflowNotFoundError(f"no workflow {workflow_id}")
    current = _aware(now) if now is not None else datetime.now(UTC)
    counts = {key: _count(db, _MODELS[key], workflow_id) for key, _ in OWNED}
    spend = db.scalar(
        select(func.sum(AgentExecution.estimated_cost)).where(
            AgentExecution.workflow_id == workflow_id
        )
    )

    branch: str | None = None
    iid: int | None = None
    url: str | None = None
    events = db.execute(
        select(AuditEvent.event_type, AuditEvent.event_metadata)
        .where(
            AuditEvent.workflow_id == workflow_id,
            AuditEvent.event_type.in_([AuditEventType.BRANCH_CREATED, AuditEventType.MR_CREATED]),
        )
        .order_by(AuditEvent.sequence)
    ).all()
    for event_type, metadata in events:
        data = metadata or {}
        if event_type is AuditEventType.BRANCH_CREATED and data.get("branch"):
            branch = str(data["branch"])
        elif event_type is AuditEventType.MR_CREATED:
            branch = str(data.get("source_branch") or branch or "") or None
            iid = data.get("mr_iid") if isinstance(data.get("mr_iid"), int) else iid
            url = str(data["mr_url"]) if data.get("mr_url") else url

    return DeletionPlan(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        state=workflow.current_state,
        updated_at=workflow.updated_at,
        seconds_since_activity=max(0.0, (current - _aware(workflow.updated_at)).total_seconds()),
        counts=counts,
        spend_usd=Decimal(spend) if spend is not None else None,
        branch=branch,
        merge_request_iid=iid,
        merge_request_url=url,
        evaluation_running=evaluation_running(db, workflow_id, now=current),
    )


def delete_workflow(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    actor: str,
    force: bool = False,
    now: datetime | None = None,
) -> DeletionResult:
    """Delete ``workflow_id`` and everything it owns. Does not commit.

    ``force`` lets a workflow that may still be running, or that is being evaluated, go: the caller
    has been told and has said to go on. Raises ``WorkflowNotFoundError`` or
    ``WorkflowMayStillBeRunningError``.
    """
    plan = plan_deletion(db, workflow_id, now=now)
    if plan.may_still_be_running and not force:
        raise WorkflowMayStillBeRunningError(
            f"workflow {str(workflow_id)[:8]} is {plan.state.value} and was active "
            f"{int(plan.seconds_since_activity // 60)} minute(s) ago"
        )
    if plan.evaluation_running and not force:
        raise WorkflowMayStillBeRunningError(
            f"an evaluation of workflow {str(workflow_id)[:8]} is running"
        )
    # In the order of ``OWNED`` (artefacts point at the runs that made them); the workflow last.
    for model in OWNED_MODELS:
        db.execute(delete(model).where(model.workflow_id == workflow_id))
    db.execute(delete(Workflow).where(Workflow.workflow_id == workflow_id))
    db.expire_all()
    logger.warning(
        "workflow deleted: %s (%s, state %s) by %s; removed %s",
        workflow_id,
        scrub(plan.name)[:80],
        plan.state.value,
        scrub(actor),
        ", ".join(f"{n} {key}" for key, n in plan.counts.items()),
    )
    return DeletionResult(workflow_id=workflow_id, name=plan.name, counts=plan.counts)


__all__ = [
    "OWNED",
    "OWNED_MODELS",
    "RECENT_ACTIVITY_SECONDS",
    "RUNNING_STATES",
    "DeletionPlan",
    "DeletionResult",
    "WorkflowMayStillBeRunningError",
    "WorkflowNotFoundError",
    "delete_workflow",
    "evaluation_running",
    "plan_deletion",
]
