"""The workflow state machine.

This is the only place in the application allowed to change
``Workflow.current_state``. Application code (future agents, the API
layer, LangGraph nodes) must go through
``WorkflowStateMachine.transition`` rather than assigning
``workflow.current_state`` directly, so transition rules stay centralized
and every change is validated against `gtaf_factory.orchestrator.state_machine.
transitions.ALLOWED_TRANSITIONS`.

The machine is deliberately independent of LangGraph: it takes a SQLAlchemy
``Session`` and a ``Workflow`` row and knows nothing about graphs, nodes,
or checkpoints. A future LangGraph node calls this machine; this machine
never calls into LangGraph.
"""

import uuid
from collections.abc import Callable

from sqlalchemy.orm import Session

from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.ci.gate_guard import (
    CI_GATED_STATES,
    evaluate_workflow_gate,
    record_gate_rejection,
)
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.intervention import (
    SEND_BACK_FROM,
    base_iteration_limit,
    record_refusal,
    refusal_for,
)
from gtaf_factory.orchestrator.state_machine.states import WorkflowState
from gtaf_factory.orchestrator.state_machine.transitions import (
    RESTORABLE_FROM_FAILED,
    STAGE_RESUME_TARGETS,
    get_allowed_targets,
)
from gtaf_factory.validation_engine.gate import GatePolicy


def _lock_current_state(db: Session, workflow: Workflow) -> None:
    """Take the workflow row's lock and read its state as the database has it now.

    Two requests that both saw ``AWAITING_PRODUCT_APPROVAL`` (a double click, two reviewers) must
    not both pass the validation below: the second one waits here until the first commits, then
    sees the new state and is refused as an invalid transition. Callers that hand in something
    other than a stored ``Workflow`` (a stand-in in a unit test) keep the old behaviour.
    """
    if not isinstance(workflow, Workflow) or not hasattr(db, "refresh"):
        return
    db.flush()
    db.refresh(workflow, with_for_update=True)


# Called after a transition is validated and applied, before or alongside
# commit, with (workflow, from_state, to_state). Audit-event persistence
# belongs to the audit service; this hook is where `STATE_TRANSITION`
# AuditEvent recording is wired in without the state machine importing
# the audit service directly (see ``state_machine.audit``).
TransitionListener = Callable[[Workflow, WorkflowState, WorkflowState], None]


class WorkflowStateMachine:
    """Validates and applies workflow state transitions."""

    def __init__(
        self,
        listeners: list[TransitionListener] | None = None,
        ci_gate_policy: GatePolicy | None = None,
        max_engineering_iterations: int | None = None,
    ) -> None:
        self._listeners: list[TransitionListener] = list(listeners) if listeners else []
        self._ci_gate_policy = ci_gate_policy or GatePolicy()
        # None: the retry policy's ``review_loop.max_engineering_iterations`` (the one source),
        # read when a transition first needs it. A caller that already holds a policy engine
        # passes its value; nothing else sets the limit.
        self._max_engineering_iterations = max_engineering_iterations

    def add_listener(self, listener: TransitionListener) -> None:
        """Register a callback invoked on every successful transition.

        Used to hook in `AuditEvent` recording (event_type
        ``STATE_TRANSITION``, metadata ``{"from_state", "to_state",
        "workflow_id"}``) without this module depending on the audit
        service.
        """
        self._listeners.append(listener)

    def can_transition(self, current_state: WorkflowState, target_state: WorkflowState) -> bool:
        """Return whether ``current_state -> target_state`` is an allowed transition."""
        return target_state in get_allowed_targets(current_state)

    @property
    def max_engineering_iterations(self) -> int:
        if self._max_engineering_iterations is None:
            self._max_engineering_iterations = base_iteration_limit()
        return self._max_engineering_iterations

    def transition(
        self,
        db: Session,
        workflow: Workflow,
        target_state: WorkflowState,
        *,
        resolution_approval_id: uuid.UUID | None = None,
    ) -> Workflow:
        """Move ``workflow`` to ``target_state`` if the transition is valid.

        Validates first; the workflow object and database are left
        untouched if the transition is invalid. Entering ``REVIEW_RUNNING`` or ``REVIEW_PASSED``
        additionally requires the CI gate to pass for the workflow's current iteration
        (Decision 5: AI review cannot override a deterministic failure). The gate is evaluated
        here, from the stored CI result, so no caller can skip it; a refusal writes an audit
        event and raises ``InvalidWorkflowTransitionError`` with the gate's reason, leaving the
        workflow untouched. On success, mutates
        ``workflow.current_state``, flushes the change through ``db``, and
        notifies registered listeners. Three guards live in the same place
        (``gtaf_factory.orchestrator.state_machine.intervention``): ``CHANGES_REQUIRED -> ENGINEERING_RUNNING``
        is refused when the workflow's iteration limit is reached; entering
        ``HUMAN_INTERVENTION_REQUIRED`` requires the limit reached (from ``CHANGES_REQUIRED``) or a
        ``failed`` review decision (from ``REVIEW_RUNNING``); and leaving it requires
        ``resolution_approval_id``, the id of a human's unused resolution that matches the target.
        A refused transition writes an audit event and raises ``InvalidWorkflowTransitionError``
        with the reason. This method is also the one place ``Workflow.iteration_count`` changes:
        it adds one when the workflow is sent back to ``CHANGES_REQUIRED`` from ``CI_RUNNING`` or
        ``REVIEW_RUNNING``. Does not call ``db.commit()`` —
        callers own the transaction boundary, consistent with the rest of
        the persistence layer (see database/session.py).
        """
        _lock_current_state(db, workflow)
        current_state = workflow.current_state

        if not self.can_transition(current_state, target_state):
            raise InvalidWorkflowTransitionError(
                current_state=current_state,
                target_state=target_state,
                workflow_id=getattr(workflow, "workflow_id", None),
            )

        if target_state in CI_GATED_STATES:
            decision = evaluate_workflow_gate(db, workflow.workflow_id, policy=self._ci_gate_policy)
            if not decision.passed:
                record_gate_rejection(db, workflow, current_state, target_state, decision)
                raise InvalidWorkflowTransitionError(
                    current_state=current_state,
                    target_state=target_state,
                    workflow_id=workflow.workflow_id,
                    reason=f"the CI gate is {decision.outcome.value}: {decision.reason}",
                )

        refusal = refusal_for(
            db, workflow, target_state, self.max_engineering_iterations, resolution_approval_id
        )
        if refusal is not None:
            record_refusal(db, workflow, target_state, refusal, self.max_engineering_iterations)
            raise InvalidWorkflowTransitionError(
                current_state=current_state,
                target_state=target_state,
                workflow_id=workflow.workflow_id,
                reason=refusal.reason,
            )

        if target_state is WorkflowState.CHANGES_REQUIRED and current_state in SEND_BACK_FROM:
            # THE place ``Workflow.iteration_count`` is written. Never reset.
            workflow.iteration_count = int(workflow.iteration_count or 0) + 1

        workflow.current_state = target_state
        db.add(workflow)
        db.flush()

        for listener in self._listeners:
            listener(workflow, current_state, target_state)

        return workflow

    def restore_from_failed(
        self,
        db: Session,
        workflow: Workflow,
        last_valid_state: WorkflowState,
    ) -> Workflow:
        """Return a ``FAILED`` workflow to ``last_valid_state`` (resume of the engineering step).

        ``ALLOWED_TRANSITIONS`` is untouched: this is a separate, narrow operation. It only
        applies to a workflow that is ``FAILED`` and only to the states in
        ``RESTORABLE_FROM_FAILED``; the caller must pass the state of the workflow's latest
        VALID checkpoint (the machine does not read checkpoints itself). Listeners run exactly
        as for a transition, so the change is audited. Anything else raises
        ``InvalidWorkflowTransitionError`` and leaves the workflow untouched.
        """
        current_state = workflow.current_state
        if current_state is not WorkflowState.FAILED or last_valid_state not in (
            RESTORABLE_FROM_FAILED
        ):
            raise InvalidWorkflowTransitionError(
                current_state=current_state,
                target_state=last_valid_state,
                workflow_id=getattr(workflow, "workflow_id", None),
            )
        workflow.current_state = last_valid_state
        db.add(workflow)
        db.flush()
        for listener in self._listeners:
            listener(workflow, current_state, last_valid_state)
        return workflow

    def restore_for_stage_resume(
        self, db: Session, workflow: Workflow, target: WorkflowState
    ) -> Workflow:
        """Return a ``FAILED`` workflow to the running state of the stage that failed.

        A separate, audited operation like ``restore_for_ci_rerun``, not a transition:
        ``ALLOWED_TRANSITIONS`` is untouched. ``target`` must be one of
        ``STAGE_RESUME_TARGETS`` (review, PM, Design); whether the failure may be resumed is
        decided by the caller (``gtaf_factory.orchestrator.stage_resume``). Listeners run as for a
        transition, so the move is audited.
        """
        current_state = workflow.current_state
        if current_state is not WorkflowState.FAILED or target not in STAGE_RESUME_TARGETS:
            raise InvalidWorkflowTransitionError(
                current_state=current_state,
                target_state=target,
                workflow_id=getattr(workflow, "workflow_id", None),
            )
        workflow.current_state = target
        db.add(workflow)
        db.flush()
        for listener in self._listeners:
            listener(workflow, current_state, target)
        return workflow

    def restore_for_ci_rerun(self, db: Session, workflow: Workflow) -> Workflow:
        """Return a ``FAILED`` workflow to ``CI_RUNNING`` so the CI step can be run again.

        Like ``restore_from_failed`` this is a separate, audited operation and not a transition:
        ``ALLOWED_TRANSITIONS`` is untouched. It only moves ``FAILED -> CI_RUNNING``; whether the
        failure was one the CI step may be re-run for (it produced no verdict) is decided by the
        caller (``gtaf_factory.orchestrator.ci.rerun``), not here. Listeners run as for a transition.
        """
        current_state = workflow.current_state
        if current_state is not WorkflowState.FAILED:
            raise InvalidWorkflowTransitionError(
                current_state=current_state,
                target_state=WorkflowState.CI_RUNNING,
                workflow_id=getattr(workflow, "workflow_id", None),
            )
        workflow.current_state = WorkflowState.CI_RUNNING
        db.add(workflow)
        db.flush()
        for listener in self._listeners:
            listener(workflow, current_state, WorkflowState.CI_RUNNING)
        return workflow
