"""The ``REVIEW_RUNNING`` step: review the change, route the workflow, audit every decision.

::

    REVIEW_RUNNING -> ReviewService.run (one review per engineering run)
        passed            -> REVIEW_PASSED     (the loop ends here; the Draft MR step follows)
        changes_required  -> CHANGES_REQUIRED  (Engineering gets the review's findings)
        failed            -> HUMAN_INTERVENTION_REQUIRED  (report stored; a human decides)

A plain class with no LangGraph in it (``make_review_node`` in ``gtaf_factory.orchestrator.graph.nodes`` is the
thin node around it), like ``CiStepService``.

**Failure routing** (every route audits ``review_routed`` with its category; the model-level
failure itself was already audited by ``ReviewService``):

=================================================  ==========================================
what happened                                      what the step does
=================================================  ==========================================
``RATE_LIMITED`` / ``TIMEOUT`` / ``LLM_API_ERROR`` retry per ``retry_for(category)`` (attempts
                                                   and backoff from the retry policy); when
                                                   exhausted the workflow *stays* in
                                                   ``REVIEW_RUNNING``: outcome ``stalled``, a
                                                   ``FAILURE`` event and a FAILED-status
                                                   checkpoint record it, and calling the step
                                                   again resumes
``INVALID_OUTPUT`` / ``GUARDRAIL_VIOLATION``       ``FAILED`` (the Reviewer already used its
                                                   own correction retries)
``CI_GATE_NOT_PASSED``, independence violation     ``FAILED`` (policy: never retried)
``DIFF_UNAVAILABLE``                               a transient cause (network, timeout, rate
                                                   limit) is retried under the stage plan
                                                   (``STAGE_TRANSIENT``: waits of about 10 s,
                                                   30 s, 90 s, after waiting for the network
                                                   when the machine is offline); still failing,
                                                   the workflow *pauses* in ``REVIEW_RUNNING``
                                                   (outcome ``stalled``, resumable, with git's
                                                   evidence); a head mismatch or a permission
                                                   error is not retried and goes to ``FAILED``:
                                                   retrying cannot change it
any other input error                              ``FAILED``
=================================================  ==========================================

A move to ``FAILED`` writes a FAILED checkpoint recording the state the workflow was in; the
earlier VALID checkpoints are never touched, so the last valid state survives (FR-02, FR-19).

**Idempotent and re-entrant.** ``ReviewService.run`` returns the stored review when one already
exists for the current engineering run, without calling the model. So an interrupted step can be
run again: a finished review is reused and routed, no review yet means a fresh one. Nothing
upstream (story, design, engineering run, CI result) is read for regeneration, only for
identity. A workflow that was already routed returns that outcome and changes nothing.

No loop is closed here: routing to ``CHANGES_REQUIRED`` is one transition. Sending the workflow
back through Engineering, and bounding it (the iteration limit, the escalation), belongs to
``gtaf_factory.orchestrator.engineer.step`` and the state machine. The Reviewer's own ``failed`` decision is
escalated here, at once and whatever the iteration count (``gtaf_factory.orchestrator.escalation``).
"""

from __future__ import annotations

import enum
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.escalation import EscalationReason, EscalationService
from gtaf_factory.orchestrator.review.exceptions import (
    ReviewError,
    ReviewFailureCategory,
    ReviewGenerationFailedError,
    ReviewInputError,
    ReviewNotAllowedError,
)
from gtaf_factory.orchestrator.review.service import ReviewRunResult, ReviewService
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.transient import TransientRetry, record_pause, stage_retry_spec
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.validation_engine.gate import GatePolicy

logger = get_logger(__name__)

ACTOR_ID = "review_step"

#: Model-provider failures worth retrying under the retry policy (the policy's own names).
RETRYABLE_PROVIDER_CATEGORIES = frozenset(
    {
        ReviewFailureCategory.RATE_LIMITED,
        ReviewFailureCategory.TIMEOUT,
        ReviewFailureCategory.LLM_API_ERROR,
    }
)

_ROUTED_STATES = frozenset(
    {
        WorkflowState.REVIEW_PASSED,
        WorkflowState.CHANGES_REQUIRED,
        WorkflowState.HUMAN_INTERVENTION_REQUIRED,
        WorkflowState.FAILED,
    }
)


class ReviewStepError(Exception):
    """The step cannot run for this workflow (wrong state, unknown workflow)."""


class ReviewOutcome(enum.StrEnum):
    PASSED = "passed"  # -> REVIEW_PASSED
    CHANGES_REQUIRED = "changes_required"  # -> CHANGES_REQUIRED
    ESCALATED = "escalated"  # the Reviewer's decision `failed` -> HUMAN_INTERVENTION_REQUIRED
    FAILED = "failed"  # the review could not be produced -> FAILED
    STALLED = "stalled"  # retries exhausted; still REVIEW_RUNNING, resumable


class StepOutcome(enum.StrEnum):
    ROUTED = "routed"  # this call reviewed (or reused a review) and moved the workflow
    ALREADY_ROUTED = "already_routed"  # the workflow had been routed before; nothing changed
    STALLED = "stalled"  # nothing moved; call again to resume


@dataclass(frozen=True, slots=True)
class ReviewStepResult:
    workflow_id: uuid.UUID
    iteration: int | None
    outcome: ReviewOutcome
    from_state: WorkflowState
    to_state: WorkflowState
    step_outcome: StepOutcome
    decision: str | None = None  # the Reviewer's decision, when there was a review
    category: str | None = None  # the failure category, when there was a failure
    review_artefact_id: str | None = None  # the review's lineage id
    review_version: int | None = None
    reused: bool = False  # an existing review was used: the model was not called
    error: str | None = None


_OUTCOME_BY_STATE = {
    WorkflowState.REVIEW_PASSED: ReviewOutcome.PASSED,
    WorkflowState.CHANGES_REQUIRED: ReviewOutcome.CHANGES_REQUIRED,
    WorkflowState.HUMAN_INTERVENTION_REQUIRED: ReviewOutcome.ESCALATED,
    WorkflowState.FAILED: ReviewOutcome.FAILED,
}


class ReviewStepService:
    def __init__(
        self,
        db: Session,
        review_service: ReviewService,
        *,
        policy: PolicyEngine | None = None,
        gate_policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
        sleep: Callable[[float], None] = time.sleep,
        escalation: EscalationService | None = None,
        network_wait: Callable[[str], bool] = wait_if_offline,
    ) -> None:
        self._db = db
        self._review = review_service
        self._policy = policy
        self._escalation = escalation or EscalationService(db, policy=policy)
        self._gate_policy = gate_policy
        self._sleep = sleep
        self._network_wait = network_wait
        self._audit = AuditService(db)
        self._artefacts = ArtefactService(db)

    # ----- the step ------------------------------------------------------------------------

    @in_stage("review")
    def run(self, workflow_id: uuid.UUID) -> ReviewStepResult:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise ReviewStepError(f"workflow {workflow_id} not found")
        start_state = workflow.current_state
        run = current_engineering_run(self._artefacts, workflow_id)
        iteration = run.content.get("iteration") if run is not None else None
        if start_state is not WorkflowState.REVIEW_RUNNING:
            return self._already_routed(workflow, iteration)

        provider_failures = 0
        diff_attempts = 0
        diff_retry = TransientRetry(
            stage_retry_spec(self._policy), sleep=self._sleep, network_wait=self._network_wait
        )
        while True:
            try:
                result = self._review.run(workflow_id, iteration)
                break
            except ReviewGenerationFailedError as exc:
                if exc.category in RETRYABLE_PROVIDER_CATEGORIES and exc.transient:
                    provider_failures += 1
                    spec = self._retry_spec(exc.category)
                    delay = spec.delay(provider_failures - 1)
                    if exc.retry_after is not None and spec.honor_retry_after:
                        if exc.retry_after > spec.backoff_max_seconds:
                            # Longer than the policy will wait: stop here, resumable.
                            return self._stall(workflow, exc, provider_failures)
                        delay = exc.retry_after
                    if provider_failures < spec.max_attempts:
                        self._note_retry(workflow, exc, provider_failures, spec.max_attempts, delay)
                        self._sleep(delay)
                        continue
                    return self._stall(workflow, exc, provider_failures)
                return self._fail(workflow, exc)
            except ReviewInputError as exc:
                diff_attempts += 1
                if exc.category is ReviewFailureCategory.DIFF_UNAVAILABLE and exc.retryable:
                    delay = diff_retry.next_delay(diff_attempts)
                    if delay is None:
                        # Still unreachable after the stage plan: pause, never fail, on a
                        # temporary cause. Running the step again resumes from here.
                        return self._pause_on_diff(workflow, exc, diff_attempts)
                    self._note_retry(workflow, exc, diff_attempts, diff_retry.max_attempts, delay)
                    diff_retry.wait(delay, "the review's diff download")
                    continue
                return self._fail(workflow, exc, attempts=diff_attempts)
            except ReviewNotAllowedError as exc:
                if exc.category is ReviewFailureCategory.INVALID_WORKFLOW_STATE:
                    raise ReviewStepError(str(exc)) from exc
                return self._fail(workflow, exc)
        return self._route(workflow, result, start_state)

    # ----- routing -------------------------------------------------------------------------

    def _route(
        self, workflow: Workflow, result: ReviewRunResult, from_state: WorkflowState
    ) -> ReviewStepResult:
        decision = result.decision
        review = result.review_artefact
        if decision == "passed":
            target, outcome = WorkflowState.REVIEW_PASSED, ReviewOutcome.PASSED
        elif decision == "changes_required":
            target, outcome = WorkflowState.CHANGES_REQUIRED, ReviewOutcome.CHANGES_REQUIRED
        else:  # "failed": a human has to look at it: escalate, whatever the iteration count
            return self._escalate(workflow, result, from_state)

        self._record_route(
            workflow,
            target,
            outcome,
            iteration=result.iteration,
            decision=decision,
            review=review,
            reused=result.reused,
        )
        self._transition(
            workflow,
            target,
            {
                "review_artefact_id": str(review.artefact_id),
                "review_version": review.version,
                "review_decision": decision,
                "iteration": result.iteration,
            },
        )
        CheckpointService(self._db).create(
            workflow.workflow_id,
            target,
            iteration_count=workflow.iteration_count,
            artefact_refs=[review.id],
            orchestrator_context={
                "step": "review",
                "iteration": result.iteration,
                "review_decision": decision,
                "review_artefact_id": str(review.artefact_id),
            },
        )
        self._db.commit()
        return ReviewStepResult(
            workflow_id=workflow.workflow_id,
            iteration=result.iteration,
            outcome=outcome,
            from_state=from_state,
            to_state=target,
            step_outcome=StepOutcome.ROUTED,
            decision=decision,
            review_artefact_id=str(review.artefact_id),
            review_version=review.version,
            reused=result.reused,
        )

    def _escalate(
        self, workflow: Workflow, result: ReviewRunResult, from_state: WorkflowState
    ) -> ReviewStepResult:
        """The Reviewer decided ``failed`` ("Failed / Human Intervention Required"): hand the
        workflow to a human now. The escalation service stores the report, moves the state
        (the state machine checks that the decision really is ``failed``), audits and commits."""
        review = result.review_artefact
        self._record_route(
            workflow,
            WorkflowState.HUMAN_INTERVENTION_REQUIRED,
            ReviewOutcome.ESCALATED,
            iteration=result.iteration,
            decision=result.decision,
            review=review,
            reused=result.reused,
            note="the Reviewer decided 'failed': escalated to a human",
        )
        escalated = self._escalation.escalate(
            workflow.workflow_id, EscalationReason.REVIEWER_REQUESTED
        )
        return ReviewStepResult(
            workflow_id=workflow.workflow_id,
            iteration=result.iteration,
            outcome=ReviewOutcome.ESCALATED,
            from_state=from_state,
            to_state=escalated.to_state,
            step_outcome=StepOutcome.ROUTED,
            decision=result.decision,
            review_artefact_id=str(review.artefact_id),
            review_version=review.version,
            reused=result.reused,
        )

    def _fail(
        self, workflow: Workflow, error: ReviewError, *, attempts: int | None = None
    ) -> ReviewStepResult:
        """Route a review that could not be produced to ``FAILED``, previous state preserved.

        The FAILED checkpoint keeps the evidence (``diagnostics``: for a diff, the git command,
        its exit code and the end of its error output), how often it was tried and whether the
        cause was transient, so the failure card can say what really happened."""
        from_state = workflow.current_state
        message = default_redactor.redact(str(error))
        category = error.category.value
        diagnostics = default_redactor.redact_obj(dict(getattr(error, "details", None) or {}))
        retryable = getattr(error, "retryable", None)
        if isinstance(error, ReviewGenerationFailedError):
            retryable = error.transient
            attempts = attempts if attempts is not None else error.attempts
        self._record_route(
            workflow,
            WorkflowState.FAILED,
            ReviewOutcome.FAILED,
            iteration=error.iteration,
            category=category,
            note=message,
            details=diagnostics or None,
        )
        self._transition(
            workflow,
            WorkflowState.FAILED,
            {"failure_category": category, "iteration": error.iteration},
        )
        CheckpointService(self._db).create(
            workflow.workflow_id,
            WorkflowState.FAILED,
            status=CheckpointStatus.FAILED,
            iteration_count=workflow.iteration_count,
            error_message=message[:500],
            orchestrator_context={
                "step": "review",
                "iteration": error.iteration,
                "failure_category": category,
                "reason": getattr(error, "reason", None),
                "retryable": retryable,
                "attempts": attempts,
                "diagnostics": diagnostics,
                "last_valid_state": str(from_state),
            },
        )
        self._db.commit()
        return ReviewStepResult(
            workflow_id=workflow.workflow_id,
            iteration=error.iteration,
            outcome=ReviewOutcome.FAILED,
            from_state=from_state,
            to_state=WorkflowState.FAILED,
            step_outcome=StepOutcome.ROUTED,
            category=category,
            error=message,
        )

    def _stall(
        self, workflow: Workflow, error: ReviewGenerationFailedError, attempts: int
    ) -> ReviewStepResult:
        """Retries exhausted on a transient provider failure: record it, stay in place."""
        message = default_redactor.redact(str(error))
        category = error.category.value
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.FAILURE,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "review_stalled",
                "workflow_id": str(workflow.workflow_id),
                "iteration": error.iteration,
                "category": category,
                "attempts": attempts,
                "state": str(workflow.current_state),
                "resumable": True,
                "reason": message,
            },
        )
        CheckpointService(self._db).create(
            workflow.workflow_id,
            workflow.current_state,
            status=CheckpointStatus.FAILED,
            iteration_count=workflow.iteration_count,
            error_message=message[:500],
            orchestrator_context={
                "step": "review",
                "iteration": error.iteration,
                "failure_category": category,
                "resumable": True,
            },
        )
        self._db.commit()
        return ReviewStepResult(
            workflow_id=workflow.workflow_id,
            iteration=error.iteration,
            outcome=ReviewOutcome.STALLED,
            from_state=workflow.current_state,
            to_state=workflow.current_state,
            step_outcome=StepOutcome.STALLED,
            category=category,
            error=message,
        )

    def _pause_on_diff(
        self, workflow: Workflow, error: ReviewInputError, attempts: int
    ) -> ReviewStepResult:
        """The diff stayed unreachable for a temporary reason: record a pause, stay in place."""
        message = default_redactor.redact(str(error))
        category = error.category.value
        record_pause(
            self._db,
            workflow,
            stage="review",
            category=category,
            message=message,
            actor_id=ACTOR_ID,
            attempts=attempts,
            iteration=error.iteration,
            reason=error.reason,
            diagnostics=error.details,
        )
        self._db.commit()
        return ReviewStepResult(
            workflow_id=workflow.workflow_id,
            iteration=error.iteration,
            outcome=ReviewOutcome.STALLED,
            from_state=workflow.current_state,
            to_state=workflow.current_state,
            step_outcome=StepOutcome.STALLED,
            category=category,
            error=message,
        )

    # ----- pieces --------------------------------------------------------------------------

    def _retry_spec(self, category: ReviewFailureCategory) -> Any:
        return (self._policy or default_policy()).retry_for(category.value)

    def _note_retry(
        self,
        workflow: Workflow,
        error: ReviewError,
        attempt: int,
        max_attempts: int,
        delay_seconds: float | None = None,
    ) -> None:
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.RETRY,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "review_retry",
                "workflow_id": str(workflow.workflow_id),
                "iteration": error.iteration,
                "category": error.category.value,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "delay_seconds": delay_seconds,
            },
        )
        self._db.commit()

    def _record_route(
        self,
        workflow: Workflow,
        target: WorkflowState,
        outcome: ReviewOutcome,
        *,
        iteration: int | None,
        decision: str | None = None,
        category: str | None = None,
        review: Artefact | None = None,
        reused: bool = False,
        note: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """One ``review_routed`` event per routing decision, with the category when it failed."""
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.REVIEW_DECISION,
            actor_type=AuditActorType.SYSTEM,
            actor_id=ACTOR_ID,
            metadata={
                "event": "review_routed",
                "workflow_id": str(workflow.workflow_id),
                "iteration": iteration,
                "outcome": outcome.value,
                "decision": decision,
                "category": category,
                "from_state": str(workflow.current_state),
                "to_state": str(target),
                "review_artefact_id": str(review.artefact_id) if review is not None else None,
                "review_version": review.version if review is not None else None,
                "reused": reused,
                "note": note,
                **({"details": details} if details else {}),
            },
        )

    def _transition(self, workflow: Workflow, target: WorkflowState, extra: dict[str, Any]) -> None:
        machine = WorkflowStateMachine(
            [make_audit_listener(self._db, actor_id=ACTOR_ID, extra_metadata=extra)],
            ci_gate_policy=self._gate_policy,
        )
        machine.transition(self._db, workflow, target)

    def _already_routed(self, workflow: Workflow, iteration: Any) -> ReviewStepResult:
        """Re-entry after the workflow was routed (or when it never was in ``REVIEW_RUNNING``)."""
        state = workflow.current_state
        if state not in _ROUTED_STATES:
            raise ReviewStepError(
                f"the review step needs a workflow in REVIEW_RUNNING, not {state} "
                f"(workflow {workflow.workflow_id})"
            )
        return ReviewStepResult(
            workflow_id=workflow.workflow_id,
            iteration=iteration if isinstance(iteration, int) else None,
            outcome=_OUTCOME_BY_STATE[state],
            from_state=state,
            to_state=state,
            step_outcome=StepOutcome.ALREADY_ROUTED,
        )


__all__ = [
    "ACTOR_ID",
    "RETRYABLE_PROVIDER_CATEGORIES",
    "ReviewOutcome",
    "ReviewStepError",
    "ReviewStepResult",
    "ReviewStepService",
    "StepOutcome",
]
