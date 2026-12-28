"""Hand a workflow to a human: store the escalation report, move the state, audit it.

Two reasons escalate a workflow (docs/architecture.md, correction loop):

* ``iteration_limit_reached``: the workflow is in ``CHANGES_REQUIRED`` with its engineering runs
  used up (``gtaf_factory.orchestrator.state_machine.intervention``). Called by the engineering step before it
  would start another run. The state machine itself refuses that run, so skipping this step does
  not start a run; it only leaves the workflow waiting in ``CHANGES_REQUIRED``.
* ``reviewer_requested_intervention``: the Reviewer's decision on the current engineering run is
  ``failed`` ("Failed / Human Intervention Required"). Called by the review step. This escalates
  at once, whatever the iteration count.

What it does, in this order, in one transaction that it commits at the end: build the report from
what is stored (``gtaf_factory.orchestrator.escalation.report``, no model call) and validate it against its
schema; store it as the next version of the workflow's ``ESCALATION_REPORT`` lineage (parents: the
latest review and the latest engineering run, so it is reachable in the traceability walk from
both); move the workflow through the state machine, which checks the entry guard again; write the
audit events and a checkpoint.

``review_loop.on_exhaustion`` decides what a reached *limit* becomes:
``human_intervention_required`` (the shipped value) or ``failed`` (the workflow goes to
``FAILED`` with the report still stored).
The Reviewer's own request always goes to a human.

Audit events, so that this route is told apart from the technical ``FAILED`` routes:
``LOOP_LIMIT_REACHED`` (limit reached, with the counts), ``ESCALATION_ENTERED`` (category = the
reason, the report's id and version), and for the ``failed`` setting a ``FAILURE`` event named
``loop_limit_failed``. Nothing is overwritten or deleted: earlier iterations' runs, CI results,
reviews and earlier report versions stay as they are.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.escalation.report import build_report_content
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.intervention import (
    iteration_limit_reached,
    review_decision_for_current_run,
)
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.policy_engine import PolicyEngine

logger = get_logger(__name__)

ACTOR_ID = "escalation"
PRODUCED_BY = "escalation"


class EscalationReason(enum.StrEnum):
    LIMIT_REACHED = "iteration_limit_reached"
    REVIEWER_REQUESTED = "reviewer_requested_intervention"


class EscalationError(Exception):
    """The workflow cannot be escalated for this reason (wrong state, limit not reached...)."""


@dataclass(frozen=True, slots=True)
class EscalationResult:
    workflow_id: uuid.UUID
    reason: EscalationReason
    from_state: WorkflowState
    to_state: WorkflowState  # HUMAN_INTERVENTION_REQUIRED, or FAILED for on_exhaustion=failed
    report: Artefact

    @property
    def escalated(self) -> bool:
        return self.to_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED


class EscalationService:
    def __init__(self, db: Session, *, policy: PolicyEngine | None = None) -> None:
        self._db = db
        self._policy = policy
        self._artefacts = ArtefactService(db)
        self._audit = AuditService(db)
        self._validator = ArtefactValidator()

    @property
    def base_limit(self) -> int:
        return (self._policy or default_policy()).review_loop().max_engineering_iterations

    def limit_reached(self, workflow: Workflow) -> bool:
        """True when ``workflow`` may not start another engineering run."""
        return iteration_limit_reached(workflow, self.base_limit)

    def escalate(self, workflow_id: uuid.UUID, reason: EscalationReason) -> EscalationResult:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise EscalationError(f"workflow {workflow_id} not found")
        from_state = workflow.current_state
        self._require(workflow, reason)

        spec = (self._policy or default_policy()).review_loop()
        fails = reason is EscalationReason.LIMIT_REACHED and spec.on_exhaustion == "failed"
        target = WorkflowState.FAILED if fails else WorkflowState.HUMAN_INTERVENTION_REQUIRED
        outcome = "failed" if fails else "human_intervention_required"

        if reason is EscalationReason.LIMIT_REACHED:
            self._audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.LOOP_LIMIT_REACHED,
                actor_type=AuditActorType.SYSTEM,
                actor_id=ACTOR_ID,
                metadata={
                    "event": "iteration_limit_reached",
                    "workflow_id": str(workflow_id),
                    "iteration_count": workflow.iteration_count,
                    "max_engineering_iterations": self.base_limit,
                    "granted_iterations": workflow.granted_iterations,
                    "allowed_iterations": self.base_limit + workflow.granted_iterations,
                    "on_exhaustion": spec.on_exhaustion,
                },
            )

        report = self._store_report(workflow, reason, outcome)
        meta = {
            "escalation_category": reason.value,
            "escalation_report_id": str(report.artefact_id),
            "escalation_report_version": report.version,
        }
        machine = WorkflowStateMachine(
            [make_audit_listener(self._db, actor_id=ACTOR_ID, extra_metadata=meta)],
            max_engineering_iterations=self.base_limit,
        )
        machine.transition(self._db, workflow, target)

        self._record_entry(workflow, reason, from_state, target, report)
        self._checkpoint(workflow, reason, from_state, target, report)
        self._db.commit()
        logger.warning(
            "workflow %s: %s -> %s (%s, iteration_count %s)",
            workflow_id,
            from_state,
            target,
            reason.value,
            workflow.iteration_count,
        )
        return EscalationResult(workflow_id, reason, from_state, target, report)

    # -- pieces ---------------------------------------------------------------------------

    def _require(self, workflow: Workflow, reason: EscalationReason) -> None:
        state = workflow.current_state
        if reason is EscalationReason.LIMIT_REACHED:
            if state is not WorkflowState.CHANGES_REQUIRED or not self.limit_reached(workflow):
                raise EscalationError(
                    f"the iteration limit is not reached for a workflow in {state} "
                    f"(iteration_count {workflow.iteration_count})"
                )
        else:
            decision = review_decision_for_current_run(self._db, workflow.workflow_id)
            if state is not WorkflowState.REVIEW_RUNNING or decision != "failed":
                raise EscalationError(
                    f"a Reviewer-requested escalation needs a workflow in REVIEW_RUNNING whose "
                    f"current review decided 'failed', not {state} / {decision!r}"
                )

    def _store_report(self, workflow: Workflow, reason: EscalationReason, outcome: str) -> Artefact:
        content = build_report_content(
            self._db, workflow, reason=reason.value, outcome=outcome, base_limit=self.base_limit
        )
        result = self._validator.validate(
            ArtefactType.ESCALATION_REPORT,
            content,
            ValidationContext(artefact_repository=self._artefacts),
        )
        if not result.valid:  # a bug in the builder, never something to store
            raise EscalationError(
                "the escalation report is invalid: "
                + "; ".join(f"{e.path}: {e.message}" for e in result.errors[:5])
            )
        parents = self._parents(content)
        existing = self._latest_report(workflow.workflow_id)
        if existing is None:
            return self._artefacts.create(
                workflow_id=workflow.workflow_id,
                type=ArtefactType.ESCALATION_REPORT,
                content=content,
                produced_by=PRODUCED_BY,
                status=ArtefactStatus.DRAFT,
                parent_ids=parents,
                actor_type=AuditActorType.SYSTEM,
            )
        return self._artefacts.create_version(
            existing.artefact_id,
            content,
            produced_by=PRODUCED_BY,
            status=ArtefactStatus.DRAFT,
            parent_ids=parents,
            actor_type=AuditActorType.SYSTEM,
        )

    def _latest_report(self, workflow_id: uuid.UUID) -> Artefact | None:
        reports = [
            a
            for a in self._artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.ESCALATION_REPORT
        ]
        if not reports:
            return None
        return max(reports, key=lambda a: (a.created_at, a.version))

    @staticmethod
    def _parents(content: dict) -> list[uuid.UUID]:  # type: ignore[type-arg]
        """The latest review (if any) and the latest engineering run."""
        parents: list[uuid.UUID] = []
        latest = content["iterations"][-1]
        reviewed = [e["review_id"] for e in content["iterations"] if e["review_id"]]
        if reviewed:
            parents.append(uuid.UUID(reviewed[-1]))
        parents.append(uuid.UUID(latest["engineering_run_id"]))
        return parents

    def _record_entry(
        self,
        workflow: Workflow,
        reason: EscalationReason,
        from_state: WorkflowState,
        target: WorkflowState,
        report: Artefact,
    ) -> None:
        content = report.content
        latest = content["iterations"][-1]
        common = {
            "workflow_id": str(workflow.workflow_id),
            "category": reason.value,
            "escalation_report_id": str(report.artefact_id),
            "escalation_report_version": report.version,
            "from_state": str(from_state),
            "to_state": str(target),
            "iteration": content["current_iteration"],
            "iteration_count": workflow.iteration_count,
            "allowed_iterations": content["allowed_iterations"],
            "latest_review_decision": latest["review_decision"],
            "unresolved_blocking_issues": len(content["unresolved_blocking_issues"]),
        }
        if target is WorkflowState.HUMAN_INTERVENTION_REQUIRED:
            self._audit.record(
                workflow_id=workflow.workflow_id,
                event_type=AuditEventType.ESCALATION_ENTERED,
                actor_type=AuditActorType.SYSTEM,
                actor_id=ACTOR_ID,
                metadata={"event": "escalation_entered", **common},
            )
        else:
            self._audit.record(
                workflow_id=workflow.workflow_id,
                event_type=AuditEventType.FAILURE,
                actor_type=AuditActorType.SYSTEM,
                actor_id=ACTOR_ID,
                metadata={"event": "loop_limit_failed", **common},
            )

    def _checkpoint(
        self,
        workflow: Workflow,
        reason: EscalationReason,
        from_state: WorkflowState,
        target: WorkflowState,
        report: Artefact,
    ) -> None:
        checkpoints = CheckpointService(self._db)
        context = {
            "step": "escalation",
            "reason": reason.value,
            "escalation_report_id": str(report.artefact_id),
            "last_valid_state": str(from_state),
        }
        if target is WorkflowState.FAILED:
            checkpoints.create(
                workflow.workflow_id,
                WorkflowState.FAILED,
                status=CheckpointStatus.FAILED,
                iteration_count=workflow.iteration_count,
                error_message=f"the correction loop reached its limit ({reason.value})",
                artefact_refs=[report.id],
                orchestrator_context=context,
            )
            return
        checkpoints.create(
            workflow.workflow_id,
            target,
            iteration_count=workflow.iteration_count,
            artefact_refs=[report.id],
            orchestrator_context={**context, "awaiting_human": True},
        )
