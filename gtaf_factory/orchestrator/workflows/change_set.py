"""A person's decision on a risky change set (``AWAITING_CHANGE_APPROVAL``; red-team G3/G4).

An engineering run whose change set deletes tests or many files, or changes install scripts,
dependencies or build files (``engineering.risky_changes``) is pushed to its own branch, and the
workflow waits here before CI runs on it. Only a person moves it on:

* ``approve``: ``CI_RUNNING`` (the delivery loop continues at CI);
* ``reject`` (a comment is required): ``CHANGES_REQUIRED``; the comment is the next engineering
  run's feedback and the rejected run counts as an iteration, like a CI or review send-back;
* ``cancel``: ``CANCELLED``.

The decision is an ``Approval`` of type ``CHANGE_SET_APPROVAL`` bound to the run's commit SHA, and
the state machine lets the workflow leave the state only with that approval's id
(``state_machine.intervention._change_set_problem``). Auto-setup never decides it.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.intervention import CHANGE_SET_TARGET
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.workflows.exceptions import (
    InvalidWorkflowOperationError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.workflows.intervention import (
    HUMAN_ACTOR_TYPE,
    InterventionNotAllowedError,
    is_human_actor_id,
)
from gtaf_factory.policy_engine import PolicyEngine

MAX_COMMENT_CHARS = 10_000


class ChangeSetDecision(enum.StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    CANCEL = "cancel"


_APPROVAL_DECISION = {
    ChangeSetDecision.APPROVE: ApprovalDecision.APPROVED,
    ChangeSetDecision.REJECT: ApprovalDecision.REJECTED,
    ChangeSetDecision.CANCEL: ApprovalDecision.CANCELLED,
}


@dataclass(frozen=True)
class PendingChangeSet:
    """What a person decides on: the run, its commit and branch, and why it needs them."""

    workflow_id: uuid.UUID
    run_artefact_id: uuid.UUID
    iteration: int | None
    commit_sha: str | None
    branch: str | None
    items: list[dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class ChangeSetResult:
    workflow: Workflow
    approval: Approval
    decision: ChangeSetDecision


def pending_change_set(db: Session, workflow_id: uuid.UUID) -> PendingChangeSet | None:
    """The change set a workflow in ``AWAITING_CHANGE_APPROVAL`` waits on (None otherwise)."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.current_state is not WorkflowState.AWAITING_CHANGE_APPROVAL:
        return None
    run = current_engineering_run(ArtefactService(db), workflow_id)
    if run is None:
        return None
    content: dict[str, Any] = dict(run.content or {})
    return PendingChangeSet(
        workflow_id=workflow_id,
        run_artefact_id=run.artefact_id,
        iteration=content.get("iteration"),
        commit_sha=content.get("commit_sha"),
        branch=content.get("branch"),
        items=[dict(i) for i in content.get("risky_changes") or []],
    )


def rejection_feedback(db: Session, workflow_id: uuid.UUID, iteration: int) -> list[str]:
    """Feedback for engineering run ``iteration`` when a person rejected the change set of run
    ``iteration - 1`` (empty otherwise): their comment and what needed their approval."""
    event = db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.workflow_id == workflow_id,
            AuditEvent.event_type == AuditEventType.CHANGE_SET_DECIDED,
        )
        .order_by(AuditEvent.sequence.desc())
        .limit(1)
    ).first()
    meta = dict(event.event_metadata or {}) if event is not None else {}
    if meta.get("decision") != ChangeSetDecision.REJECT.value:
        return []
    if meta.get("iteration") is not None and int(meta["iteration"]) != iteration - 1:
        return []
    lines = [
        "A person rejected the previous change set before CI ran on it. Their comment: "
        + str(meta.get("comment") or "").strip()
    ]
    items = meta.get("items") or []
    if items:
        lines.append("What needed their approval: " + "; ".join(str(i) for i in items[:10]))
    lines.append(
        "Do not delete tests or other files, add install scripts or change dependencies unless "
        "the story asks for it in so many words."
    )
    return lines


class ChangeSetService:
    def __init__(self, db: Session, *, policy: PolicyEngine | None = None) -> None:
        self._db = db
        self._policy = policy or default_policy()
        self._audit = AuditService(db)

    def decide(
        self,
        workflow_id: uuid.UUID,
        *,
        decision: ChangeSetDecision,
        decided_by: str,
        comment: str | None = None,
        actor_type: str = HUMAN_ACTOR_TYPE,
        automation: Any = None,
    ) -> ChangeSetResult:
        """Record a person's decision and move the workflow (see the module docstring).

        Full automation decides through a second, explicit door: ``actor_type="automation"`` with
        an ``AutomationAuthority`` that ``gtaf_factory.automation.authority.verify`` accepts."""
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise WorkflowNotFoundError(workflow_id)
        audit_actor = AuditActorType.HUMAN
        if actor_type.strip().lower() == "automation":
            from gtaf_factory.automation.authority import AutomationNotAllowedError, verify

            try:
                verify(self._db, automation, workflow_id)
            except AutomationNotAllowedError as exc:
                raise InterventionNotAllowedError(
                    f"Full automation may not decide this change set: {exc}.",
                    workflow_id=workflow_id,
                ) from exc
            decided_by = automation.actor_id
            audit_actor = AuditActorType.SYSTEM
        elif actor_type.strip().lower() != HUMAN_ACTOR_TYPE or not is_human_actor_id(decided_by):
            raise InterventionNotAllowedError(
                "Only an authenticated human may decide a risky change set: "
                f"{decided_by!r} (actor type {actor_type!r}) is not one.",
                workflow_id=workflow_id,
            )
        pending = pending_change_set(self._db, workflow_id)
        if pending is None:
            raise InvalidWorkflowOperationError(
                f"Cannot decide a change set: the workflow is in {workflow.current_state}, "
                "not AWAITING_CHANGE_APPROVAL.",
                workflow_id=workflow_id,
            )
        comment = (comment or "").strip() or None
        if decision is ChangeSetDecision.REJECT and not comment:
            raise InvalidWorkflowOperationError(
                "Rejecting a change set needs a comment: it is what the next engineering run "
                "is told to do differently.",
                workflow_id=workflow_id,
            )
        if comment is not None and len(comment) > MAX_COMMENT_CHARS:
            raise InvalidWorkflowOperationError(
                f"The comment is longer than {MAX_COMMENT_CHARS} characters.",
                workflow_id=workflow_id,
            )

        approval_decision = _APPROVAL_DECISION[decision]
        approval = Approval(
            workflow_id=workflow_id,
            approval_type=ApprovalType.CHANGE_SET_APPROVAL,
            decision=approval_decision,
            approved_by=decided_by.strip(),
            comment=comment,
            timestamp=datetime.now(UTC),
        )
        self._db.add(approval)
        self._db.flush()
        from_state = workflow.current_state
        machine = WorkflowStateMachine(
            max_engineering_iterations=self._policy.review_loop().max_engineering_iterations
        )
        machine.add_listener(make_audit_listener(self._db))
        try:
            machine.transition(
                self._db,
                workflow,
                CHANGE_SET_TARGET[approval_decision],
                resolution_approval_id=approval.approval_id,
            )
        except InvalidWorkflowTransitionError as exc:
            self._db.rollback()
            stored = self._db.get(Approval, approval.approval_id)
            if stored is not None:
                self._db.delete(stored)
            self._db.commit()
            raise InvalidWorkflowOperationError(str(exc), workflow_id=workflow_id) from exc

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.CHANGE_SET_DECIDED,
            actor_type=audit_actor,
            actor_id=decided_by.strip(),
            metadata={
                "event": "change_set_decided",
                "decision": decision.value,
                "approval_id": str(approval.approval_id),
                "comment": comment,
                "commit_sha": pending.commit_sha,
                "iteration": pending.iteration,
                "run_artefact_id": str(pending.run_artefact_id),
                "items": [f"{i.get('path')}: {i.get('detail')}" for i in pending.items[:20]],
                "from_state": str(from_state),
                "to_state": str(workflow.current_state),
            },
        )
        self._db.commit()
        return ChangeSetResult(workflow=workflow, approval=approval, decision=decision)


__all__ = [
    "ChangeSetDecision",
    "ChangeSetResult",
    "ChangeSetService",
    "PendingChangeSet",
    "pending_change_set",
    "rejection_feedback",
]
