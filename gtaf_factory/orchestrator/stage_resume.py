"""Resume a FAILED workflow at the stage that failed (review, PM, Design), not before it.

The engineering resume (``gtaf_factory.orchestrator.engineer.resume``) returns a failed workflow to
where its engineering run began, and ``gtaf_factory.orchestrator.ci.rerun`` re-runs only CI. A
workflow that failed in *review* had nowhere better to go than engineering: a review that could
not download the diff cost a whole new coding run, though the code was pushed and CI had passed.
This module returns such a workflow to the stage that failed:

=================  ======================  ===================================================
failed in          resumes at              what runs again
=================  ======================  ===================================================
review             ``REVIEW_RUNNING``      the review of the same pushed commit (CI's verdict
                                           stands; the review step re-checks the gate)
PM                 ``PM_RUNNING``          the PM run (a first run, or the revision it was)
Design             ``DESIGN_RUNNING``      the Design run (a first run, or the revision)
=================  ======================  ===================================================

* ``check_stage_resume`` says whether it is allowed, changing nothing: the workflow is FAILED,
  its last move to FAILED came from one of those stages, the failure is one a new try can change
  (not "the CI gate did not pass" or "the branch moved after CI"), and the stage has not been
  resumed too often (the policy's ``engineering.max_resumes``, the same budget idea).
* ``prepare_stage_resume`` moves it back through the state machine's audited
  ``restore_for_stage_resume`` and records who asked and why (``WORKFLOW_RESUMED``, a VALID
  checkpoint at the restored state). The caller then runs the stage.

Nothing here calls a model, runs a check or touches the remote.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener

RESUME_ACTOR: Final = "stage_resume"
#: Used when no policy is at hand; the policy's ``engineering.max_resumes`` otherwise.
DEFAULT_MAX_STAGE_RESUMES: Final = 10

#: The state each resumable stage runs in, keyed by the stage name the checkpoints use.
STAGE_STATES: Final = {
    "review": WorkflowState.REVIEW_RUNNING,
    "pm": WorkflowState.PM_RUNNING,
    "design": WorkflowState.DESIGN_RUNNING,
}
_STAGE_OF_STATE: Final = {state: stage for stage, state in STAGE_STATES.items()}

#: Failures a new try of the same stage cannot change: refused, with what to do instead.
_NOT_RESUMABLE: Final = {
    "CI_GATE_NOT_PASSED": "the CI gate did not pass, so there is nothing to review; send the "
    "work back to Engineering instead",
    "HEAD_MISMATCH": "the branch on GitLab moved after CI checked it; reviewing again would see "
    "the same moved branch. Find out what pushed to it",
}


class StageResumeRefusedError(Exception):
    """The stage may not be resumed; ``code`` is stable, the message says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class StageResumePlan:
    workflow_id: uuid.UUID
    stage: str
    target_state: WorkflowState
    category: str | None
    #: Why the stage failed (redacted; for the person's information).
    last_error: str | None
    earlier_resumes: int
    max_resumes: int


def _failed_from(db: Session, workflow_id: uuid.UUID) -> tuple[WorkflowState | None, dict]:
    """The state of the workflow's last move to FAILED, and that event's metadata."""
    events = db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.workflow_id == workflow_id,
            AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
        )
        .order_by(AuditEvent.sequence.desc())
    )
    for event in events:
        meta = dict(event.event_metadata or {})
        if str(meta.get("to_state", "")).rsplit(".", 1)[-1] != WorkflowState.FAILED.value:
            continue
        raw = str(meta.get("from_state", "")).rsplit(".", 1)[-1]
        try:
            return WorkflowState(raw), meta
        except ValueError:
            return None, meta
    return None, {}


def _earlier_resumes(db: Session, workflow_id: uuid.UUID, stage: str) -> int:
    events = AuditService(db).list_for_workflow(workflow_id)
    return sum(
        1
        for e in events
        if e.event_type is AuditEventType.WORKFLOW_RESUMED
        and (e.event_metadata or {}).get("step") == stage
        and (e.event_metadata or {}).get("resume") == "stage"
    )


def _max_resumes(policy: Any | None) -> int:
    try:
        return int(policy.engineering_retry().max_resumes)  # type: ignore[union-attr]
    except AttributeError:
        return DEFAULT_MAX_STAGE_RESUMES


def check_stage_resume(
    db: Session, workflow_id: uuid.UUID, *, policy: Any | None = None
) -> StageResumePlan:
    """The plan for resuming the failed stage, or ``StageResumeRefusedError``. Changes nothing."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise StageResumeRefusedError("workflow_not_found", "the workflow was not found")
    if workflow.current_state is not WorkflowState.FAILED:
        raise StageResumeRefusedError(
            "not_failed", f"only a FAILED workflow, this one is {workflow.current_state.value}"
        )
    from_state, moved = _failed_from(db, workflow_id)
    stage = _STAGE_OF_STATE.get(from_state) if from_state is not None else None
    if stage is None:
        where = from_state.value if from_state is not None else "an unknown state"
        raise StageResumeRefusedError(
            "other_stage",
            f"the workflow failed in {where}; resuming it there is handled by the engineering "
            "resume or the CI re-run",
        )
    checkpoints = CheckpointService(db).list_for_workflow(workflow_id)
    failed = [c for c in checkpoints if c.status is CheckpointStatus.FAILED]
    context = dict(failed[-1].orchestrator_context or {}) if failed else {}
    if context.get("step") not in (None, stage):
        raise StageResumeRefusedError(
            "other_stage",
            f"the last failure was recorded by the {context.get('step')} step, not {stage}",
        )
    category = str(
        context.get("failure_category")
        or context.get("category")
        or moved.get("failure_category")
        or ""
    )
    reason = str(context.get("reason") or "")
    for code in (category, reason):
        if code in _NOT_RESUMABLE:
            raise StageResumeRefusedError("not_resumable", _NOT_RESUMABLE[code])
    earlier = _earlier_resumes(db, workflow_id, stage)
    limit = _max_resumes(policy)
    if earlier >= limit:
        raise StageResumeRefusedError(
            "too_many", f"the {stage} stage was already resumed {earlier} times (limit {limit})"
        )
    message = failed[-1].error_message if failed and context.get("step") == stage else None
    return StageResumePlan(
        workflow_id=workflow_id,
        stage=stage,
        target_state=STAGE_STATES[stage],
        category=category or None,
        last_error=str(message)[:500] if message else None,
        earlier_resumes=earlier,
        max_resumes=limit,
    )


def prepare_stage_resume(
    db: Session, workflow_id: uuid.UUID, *, by: str, policy: Any | None = None
) -> StageResumePlan:
    """Check, then return the workflow to the failed stage's state (audited). Does not commit."""
    plan = check_stage_resume(db, workflow_id, policy=policy)
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None  # noqa: S101 - check_stage_resume found it
    machine = WorkflowStateMachine([make_audit_listener(db, actor_id=RESUME_ACTOR)])
    machine.restore_for_stage_resume(db, workflow, plan.target_state)
    AuditService(db).record(
        workflow_id=workflow_id,
        event_type=AuditEventType.WORKFLOW_RESUMED,
        actor_type=AuditActorType.HUMAN,
        actor_id=by,
        metadata={
            "step": plan.stage,
            "resume": "stage",
            "restored_state": plan.target_state.value,
            "failure_category": plan.category,
            "failure": plan.last_error,
            "resume_number": plan.earlier_resumes + 1,
        },
    )
    CheckpointService(db).create(
        workflow_id,
        plan.target_state,
        iteration_count=workflow.iteration_count,
        orchestrator_context={"step": plan.stage, "resumed": True},
        record_audit_event=False,
    )
    return plan


__all__ = [
    "STAGE_STATES",
    "StageResumePlan",
    "StageResumeRefusedError",
    "check_stage_resume",
    "prepare_stage_resume",
]
