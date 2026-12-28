"""The engineering step of the correction loop: pick the iteration, check the limit, run.

::

    READY_FOR_IMPLEMENTATION -> iteration 1
    CHANGES_REQUIRED         -> iteration N + 1   (N = the latest engineering run's iteration)
                                or, if the workflow's engineering runs are used up,
                                escalation to a human instead of a run
    then ``run_engineering(workflow_id, iteration)``, which moves the workflow on to
    ``CI_RUNNING`` (success) or ``FAILED``. A correction can never skip CI: the only way out of
    ``ENGINEERING_RUNNING`` is ``CI_RUNNING`` or ``FAILED`` (the transition table).

A plain class with no LangGraph in it (``make_run_engineering_node`` in
``gtaf_factory.orchestrator.graph.nodes`` is the thin node around it), like ``CiStepService``. The run itself
is injected as a callable so the step does not need to know how the sandbox, GitLab or the
harness are wired.

**The iteration limit is not enforced here.** It is a rule of the state machine
(``gtaf_factory.orchestrator.state_machine.intervention``): ``CHANGES_REQUIRED -> ENGINEERING_RUNNING`` is
refused once ``Workflow.iteration_count`` has reached the policy's
``review_loop.max_engineering_iterations`` plus what a human granted, whoever asks (this step, the
resume endpoint, a direct call). This step only does what the rule makes necessary: when the limit
is reached it escalates (``gtaf_factory.orchestrator.escalation``: report, ``HUMAN_INTERVENTION_REQUIRED``, or
``FAILED`` if ``review_loop.on_exhaustion`` says so) instead of attempting a run that would be
refused.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session

from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunResult
from gtaf_factory.orchestrator.escalation import EscalationReason, EscalationService
from gtaf_factory.policy_engine import PolicyEngine

logger = get_logger(__name__)

ACTOR_ID = "engineering_step"

#: ``(workflow_id, iteration) -> result``: ``run_engineering`` with its dependencies bound.
EngineeringRunner = Callable[[uuid.UUID, int], EngineeringRunResult]


class EngineeringStepError(Exception):
    """The step cannot run for this workflow (wrong state, unknown workflow)."""


class EngineeringOutcome(enum.StrEnum):
    COMPLETED = "completed"  # pushed; the workflow is in CI_RUNNING
    FAILED = "failed"  # the run failed; the workflow is FAILED (run_engineering's own routing)
    ESCALATED = "escalated"  # the limit is reached: HUMAN_INTERVENTION_REQUIRED, nothing ran
    EXHAUSTED = "exhausted"  # the limit is reached and on_exhaustion is "failed": FAILED, no run
    # pushed, but the change set needs a person first: AWAITING_CHANGE_APPROVAL (no CI yet)
    AWAITING_CHANGE_APPROVAL = "awaiting_change_approval"


@dataclass(frozen=True, slots=True)
class EngineeringStepResult:
    workflow_id: uuid.UUID
    iteration: int
    outcome: EngineeringOutcome
    from_state: WorkflowState
    to_state: WorkflowState
    run: EngineeringRunResult | None = None  # None when no run was started
    reason: str | None = None
    escalation_report_id: str | None = None  # lineage id of the report, when it escalated


class EngineeringStepService:
    def __init__(
        self,
        db: Session,
        run: EngineeringRunner,
        *,
        policy: PolicyEngine | None = None,
        escalation: EscalationService | None = None,
    ) -> None:
        self._db = db
        self._run = run
        self._escalation = escalation or EscalationService(db, policy=policy)
        self._artefacts = ArtefactService(db)

    def next_iteration(self, workflow: Workflow) -> int:
        """1 from ``READY_FOR_IMPLEMENTATION``; the latest run's iteration + 1 from
        ``CHANGES_REQUIRED``. Anything else is not a state engineering can start from."""
        state = workflow.current_state
        if state is WorkflowState.READY_FOR_IMPLEMENTATION:
            return 1
        if state is WorkflowState.CHANGES_REQUIRED:
            latest = current_engineering_run(self._artefacts, workflow.workflow_id)
            previous = latest.content.get("iteration") if latest is not None else None
            if not isinstance(previous, int) or isinstance(previous, bool):
                raise EngineeringStepError(
                    "a correction needs the engineering run it corrects, and the workflow has none"
                )
            return previous + 1
        raise EngineeringStepError(
            f"the engineering step needs a workflow in READY_FOR_IMPLEMENTATION or "
            f"CHANGES_REQUIRED, not {state} (workflow {workflow.workflow_id})"
        )

    @in_stage("engineering")
    def run(self, workflow_id: uuid.UUID) -> EngineeringStepResult:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise EngineeringStepError(f"workflow {workflow_id} not found")
        from_state = workflow.current_state
        iteration = self.next_iteration(workflow)

        if from_state is WorkflowState.CHANGES_REQUIRED and self._escalation.limit_reached(
            workflow
        ):
            return self._escalate(workflow, iteration)

        result = self._run(workflow_id, iteration)
        self._db.refresh(workflow)
        completed = result.succeeded and workflow.current_state is WorkflowState.CI_RUNNING
        waiting = (
            result.succeeded and workflow.current_state is WorkflowState.AWAITING_CHANGE_APPROVAL
        )
        if completed:
            outcome = EngineeringOutcome.COMPLETED
        elif waiting:
            outcome = EngineeringOutcome.AWAITING_CHANGE_APPROVAL
        else:
            outcome = EngineeringOutcome.FAILED
        return EngineeringStepResult(
            workflow_id=workflow_id,
            iteration=iteration,
            outcome=outcome,
            from_state=from_state,
            to_state=workflow.current_state,
            run=result,
            reason=(
                None
                if completed
                else "the change set waits for a person (risky changes)"
                if waiting
                else (result.error_message or result.error_category)
            ),
        )

    def _escalate(self, workflow: Workflow, iteration: int) -> EngineeringStepResult:
        from_state = workflow.current_state
        result = self._escalation.escalate(workflow.workflow_id, EscalationReason.LIMIT_REACHED)
        return EngineeringStepResult(
            workflow_id=workflow.workflow_id,
            iteration=iteration,  # the run that was refused
            outcome=(
                EngineeringOutcome.ESCALATED if result.escalated else EngineeringOutcome.EXHAUSTED
            ),
            from_state=from_state,
            to_state=result.to_state,
            reason=(
                f"the iteration limit is reached: iteration {iteration} was not started "
                f"(iteration_count {workflow.iteration_count})"
            ),
            escalation_report_id=str(result.report.artefact_id),
        )


__all__ = [
    "ACTOR_ID",
    "EngineeringOutcome",
    "EngineeringRunner",
    "EngineeringStepError",
    "EngineeringStepResult",
    "EngineeringStepService",
]
