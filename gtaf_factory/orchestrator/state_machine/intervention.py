"""The iteration limit and the human-intervention guards of the state machine.

These are enforced in the transition layer, like the CI gate guard
(``gtaf_factory.orchestrator.ci.gate_guard``): ``WorkflowStateMachine.transition`` calls ``refusal_for`` before
it changes anything, so no caller (the engineering node, the resume endpoint, a direct
state-machine call in a script or a test) can get around them.

**Counting.** ``Workflow.iteration_count`` is the number of times the workflow was sent back to
``CHANGES_REQUIRED``, by CI or by a review. The state machine adds one when it accepts a
transition into ``CHANGES_REQUIRED`` from ``CI_RUNNING`` or ``REVIEW_RUNNING`` and nowhere else
(that is the single place it is written; see ``WorkflowStateMachine.transition``). Every
engineering run after the first starts from a send-back, so after the first run's send-back the
count is 1, after the second's it is 2, and so on. Resuming a failed run (``restore_from_failed``)
and a human's grant (``HUMAN_INTERVENTION_REQUIRED -> CHANGES_REQUIRED``) are not send-backs, so
neither counts and nothing resets the counter.

**The limit.** A workflow may run the engineering at most ``allowed`` times:
``review_loop.max_engineering_iterations`` from the retry policy (the first run plus its
corrections) plus the workflow's ``granted_iterations`` (extra runs a human granted). A send-back
after run N gives ``iteration_count == N``, so the workflow has used N of its ``allowed`` runs:

    ``CHANGES_REQUIRED -> ENGINEERING_RUNNING``  is refused when ``iteration_count >= allowed``

With the shipped limit of 3 that is: runs 1, 2 and 3 happen, the third send-back makes the count 3,
and a fourth run is refused. Infrastructure failures (Docker, GitLab, the model provider) are not
send-backs: they are handled by the retry policy and ``FAILED`` and never touch the count.

**Escalation.** ``HUMAN_INTERVENTION_REQUIRED`` is entered from ``CHANGES_REQUIRED`` only when that
limit is reached, and from ``REVIEW_RUNNING`` only when the Reviewer's decision on the current
engineering run is ``failed``. It is left only with the id of a human's resolution
(``Approval`` of type ``INTERVENTION_RESOLUTION``) that matches the target, belongs to this
workflow, names a person and has not been used before.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run
from gtaf_factory.orchestrator.default_policy import default_policy

GUARD_ACTOR_ID = "state_machine"

#: Entering CHANGES_REQUIRED from these is a send-back: it counts.
SEND_BACK_FROM = frozenset(
    {
        WorkflowState.CI_RUNNING,
        WorkflowState.REVIEW_RUNNING,
        # a person rejected a risky change set: that run counts like a CI or review send-back
        WorkflowState.AWAITING_CHANGE_APPROVAL,
    }
)

#: What a person's decision on a risky change set authorises.
CHANGE_SET_TARGET: dict[ApprovalDecision, WorkflowState] = {
    ApprovalDecision.APPROVED: WorkflowState.CI_RUNNING,
    ApprovalDecision.REJECTED: WorkflowState.CHANGES_REQUIRED,
    ApprovalDecision.CANCELLED: WorkflowState.CANCELLED,
}

#: What a human's decision turns into (the transition it authorises).
RESOLUTION_TARGET: dict[ApprovalDecision, WorkflowState] = {
    ApprovalDecision.APPROVED: WorkflowState.CHANGES_REQUIRED,  # grant extra iterations
    ApprovalDecision.CANCELLED: WorkflowState.CANCELLED,
    ApprovalDecision.REJECTED: WorkflowState.FAILED,  # mark failed
}


def base_iteration_limit() -> int:
    """``review_loop.max_engineering_iterations`` of the retry policy (the one source)."""
    return default_policy().review_loop().max_engineering_iterations


def allowed_iterations(workflow: Workflow, base_limit: int) -> int:
    """Engineering runs this workflow may have in all: the policy's limit plus what was granted."""
    return base_limit + int(workflow.granted_iterations or 0)


def iteration_limit_reached(workflow: Workflow, base_limit: int) -> bool:
    """True when no further engineering run may start (see the module docstring)."""
    return int(workflow.iteration_count or 0) >= allowed_iterations(workflow, base_limit)


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why the guard refuses a transition the table allows."""

    reason: str
    event_type: AuditEventType
    event: str


def refusal_for(
    db: Session,
    workflow: Workflow,
    target: WorkflowState,
    base_limit: int,
    resolution_approval_id: uuid.UUID | None,
) -> Refusal | None:
    """The refusal for ``workflow -> target``, or None when these guards allow it."""
    current = workflow.current_state

    if current is WorkflowState.CHANGES_REQUIRED and target is WorkflowState.ENGINEERING_RUNNING:
        if iteration_limit_reached(workflow, base_limit):
            return Refusal(
                _limit_message(workflow, base_limit, "no further engineering run may start"),
                AuditEventType.LOOP_LIMIT_REACHED,
                "iteration_limit_transition_rejected",
            )
        return None

    if current is WorkflowState.AWAITING_CHANGE_APPROVAL and not (
        target is WorkflowState.CANCELLED and resolution_approval_id is None
    ):
        # Cancelling the workflow the usual way needs no change-set decision.
        problem = _change_set_problem(db, workflow, target, resolution_approval_id)
        if problem is None and target is WorkflowState.CHANGES_REQUIRED:
            if iteration_limit_reached(workflow, base_limit):
                problem = _limit_message(
                    workflow, base_limit, "a rejected change set cannot get another run"
                )
        if problem is None:
            return None
        return Refusal(problem, AuditEventType.FAILURE, "change_set_transition_rejected")

    if current is WorkflowState.AWAITING_HUMAN_REVIEW and target is WorkflowState.CHANGES_REQUIRED:
        revision_problem = _revision_problem(db, workflow, resolution_approval_id)
        if revision_problem is None:
            return None
        return Refusal(revision_problem, AuditEventType.FAILURE, "mr_revision_transition_rejected")

    if target is WorkflowState.HUMAN_INTERVENTION_REQUIRED:
        if current is WorkflowState.CHANGES_REQUIRED:
            if not iteration_limit_reached(workflow, base_limit):
                return Refusal(
                    _limit_message(
                        workflow,
                        base_limit,
                        "the limit is not reached yet, so there is nothing to escalate",
                    ),
                    AuditEventType.FAILURE,
                    "escalation_transition_rejected",
                )
        elif current is WorkflowState.REVIEW_RUNNING:
            decision = review_decision_for_current_run(db, workflow.workflow_id)
            if decision != "failed":
                return Refusal(
                    "the Reviewer's decision on the current engineering run is "
                    f"{decision!r}, not 'failed': only that (or the iteration limit) escalates",
                    AuditEventType.FAILURE,
                    "escalation_transition_rejected",
                )
        return None

    if current is WorkflowState.HUMAN_INTERVENTION_REQUIRED:
        problem = _resolution_problem(db, workflow, target, resolution_approval_id)
        if problem is None and target is WorkflowState.CHANGES_REQUIRED:
            if iteration_limit_reached(workflow, base_limit):
                problem = _limit_message(
                    workflow, base_limit, "the resolution granted no further engineering run"
                )
        if problem is not None:
            return Refusal(
                problem,
                AuditEventType.FAILURE,
                "intervention_resolution_rejected",
            )
    return None


def _limit_message(workflow: Workflow, base_limit: int, tail: str) -> str:
    allowed = allowed_iterations(workflow, base_limit)
    return (
        f"iteration_count is {workflow.iteration_count} of {allowed}"
        f" allowed engineering runs ({base_limit} by policy + {workflow.granted_iterations} "
        f"granted): {tail}"
    )


def _resolution_problem(
    db: Session,
    workflow: Workflow,
    target: WorkflowState,
    approval_id: uuid.UUID | None,
) -> str | None:
    """Why ``approval_id`` does not authorise leaving ``HUMAN_INTERVENTION_REQUIRED`` for
    ``target``; None when it does. A workflow in this state cannot leave without a human."""
    if approval_id is None:
        return (
            "a workflow waiting for human intervention leaves that state only through a human's "
            "resolution (POST /workflows/{id}/resolve-intervention); no resolution was given"
        )
    approval = db.get(Approval, approval_id)
    if (
        approval is None
        or approval.workflow_id != workflow.workflow_id
        or approval.approval_type is not ApprovalType.INTERVENTION_RESOLUTION
    ):
        return "the given approval is not a human resolution of this workflow's intervention"
    if not (approval.approved_by or "").strip():
        return "the resolution names no human"
    if RESOLUTION_TARGET.get(approval.decision) is not target:
        return (
            f"the resolution's decision ({approval.decision.value}) does not authorise moving "
            f"to {target.value}"
        )
    used = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == workflow.workflow_id,
            AuditEvent.event_type == AuditEventType.INTERVENTION_RESOLVED,
            AuditEvent.event_metadata["approval_id"].astext == str(approval_id),
        )
        .first()
    )
    if used is not None:
        return "this resolution was already used: every escalation needs its own human decision"
    return None


def _change_set_problem(
    db: Session, workflow: Workflow, target: WorkflowState, approval_id: uuid.UUID | None
) -> str | None:
    """Why ``approval_id`` does not authorise leaving ``AWAITING_CHANGE_APPROVAL`` for ``target``;
    None when it does. A risky change set leaves that state only through a person's unused
    ``CHANGE_SET_APPROVAL`` whose decision matches the target."""
    if approval_id is None:
        return (
            "a risky change set waits for a person (POST /workflows/{id}/approve-change-set or "
            "/reject-change-set); no decision was given"
        )
    approval = db.get(Approval, approval_id)
    if (
        approval is None
        or approval.workflow_id != workflow.workflow_id
        or approval.approval_type is not ApprovalType.CHANGE_SET_APPROVAL
    ):
        return "the given approval is not a person's decision on this workflow's change set"
    if not (approval.approved_by or "").strip():
        return "the change-set decision names no human"
    if CHANGE_SET_TARGET.get(approval.decision) is not target:
        return (
            f"the change-set decision ({approval.decision.value}) does not authorise moving "
            f"to {target.value}"
        )
    used = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == workflow.workflow_id,
            AuditEvent.event_type == AuditEventType.CHANGE_SET_DECIDED,
            AuditEvent.event_metadata["approval_id"].astext == str(approval_id),
        )
        .first()
    )
    if used is not None:
        return "this change-set decision was already used: every change set needs its own"
    return None


def _revision_problem(db: Session, workflow: Workflow, approval_id: uuid.UUID | None) -> str | None:
    """Why ``approval_id`` does not authorise a revision round on the open MR; None when it does.

    A workflow whose Draft MR waits for people leaves that state for more engineering only through
    a human's unused ``MR_REVISION_REQUEST`` approval.
    """
    if approval_id is None:
        return (
            "a workflow whose Draft MR awaits review goes back to engineering only on a human's "
            "revision request (POST /workflows/{id}/address-mr-comments); none was given"
        )
    approval = db.get(Approval, approval_id)
    if (
        approval is None
        or approval.workflow_id != workflow.workflow_id
        or approval.approval_type is not ApprovalType.MR_REVISION_REQUEST
        or approval.decision is not ApprovalDecision.APPROVED
    ):
        return "the given approval is not a human's revision request for this workflow's MR"
    if not (approval.approved_by or "").strip():
        return "the revision request names no human"
    used = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == workflow.workflow_id,
            AuditEvent.event_type == AuditEventType.MR_REVISION_REQUESTED,
            AuditEvent.event_metadata["approval_id"].astext == str(approval_id),
        )
        .first()
    )
    if used is not None:
        return "this revision request was already used: every round needs its own request"
    return None


def review_decision_for_current_run(db: Session, workflow_id: uuid.UUID) -> str | None:
    """The Reviewer's decision on the workflow's current engineering run (None: no review)."""
    artefacts = ArtefactService(db)
    run = current_engineering_run(artefacts, workflow_id)
    if run is None:
        return None
    matching = [
        a
        for a in artefacts.get_for_workflow(workflow_id)
        if a.type is ArtefactType.REVIEW_REPORT
        and a.content.get("source_engineering_run_id") == str(run.artefact_id)
        and a.content.get("source_engineering_run_version") == run.version
    ]
    if not matching:
        return None
    latest = max(matching, key=lambda a: (a.created_at, a.version))
    decision = latest.content.get("decision")
    return str(decision) if decision is not None else None


def record_refusal(
    db: Session,
    workflow: Workflow,
    target: WorkflowState,
    refusal: Refusal,
    base_limit: int,
) -> None:
    """Audit a transition the guard refused, and commit it.

    Committed on purpose, like ``gtaf_factory.orchestrator.ci.gate_guard.record_gate_rejection``: the caller is
    about to see an exception, and an unrelated rollback of its own work must not erase the record
    that someone tried to get past the limit. The workflow row is untouched.
    """
    AuditService(db).record(
        workflow_id=workflow.workflow_id,
        event_type=refusal.event_type,
        actor_type=AuditActorType.SYSTEM,
        actor_id=GUARD_ACTOR_ID,
        metadata={
            "event": refusal.event,
            "workflow_id": str(workflow.workflow_id),
            "from_state": str(workflow.current_state),
            "to_state": str(target),
            "iteration_count": workflow.iteration_count,
            "max_engineering_iterations": base_limit,
            "granted_iterations": workflow.granted_iterations,
            "allowed_iterations": allowed_iterations(workflow, base_limit),
            "reason": refusal.reason,
        },
    )
    db.commit()
