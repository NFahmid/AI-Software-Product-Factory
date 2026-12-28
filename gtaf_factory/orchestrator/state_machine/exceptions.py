"""Domain exceptions for the workflow state machine."""

import uuid

from gtaf_factory.orchestrator.state_machine.states import WorkflowState


class InvalidWorkflowTransitionError(Exception):
    """Raised when a requested workflow state transition is not allowed.

    Carries the current state, the requested (rejected) target state, and
    the workflow id (when available) so callers can log/report without
    re-deriving context, and without leaking a raw database error as the
    primary failure signal.
    """

    def __init__(
        self,
        current_state: WorkflowState,
        target_state: WorkflowState,
        workflow_id: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> None:
        self.current_state = current_state
        self.target_state = target_state
        self.workflow_id = workflow_id
        # Why a transition the table allows was refused anyway (the CI gate), if it was.
        self.reason = reason

        message = f"Invalid workflow transition: {current_state} -> {target_state}"
        if workflow_id is not None:
            message = f"{message} (workflow_id={workflow_id})"
        if reason:
            message = f"{message}: {reason}"
        super().__init__(message)
