"""Domain exceptions for the workflow application service.

These are the exceptions the API layer (``api/routes/workflows.py``)
catches and maps to HTTP status codes. They wrap/re-express the
lower-level service exceptions (state machine, artefact, checkpoint) so
the API layer has one consistent set of exception types to handle,
rather than needing to know about every underlying service's exception
hierarchy.
"""

import uuid


class WorkflowNotFoundError(Exception):
    """Raised when a requested workflow does not exist."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow not found: {workflow_id}")


class InvalidWorkflowOperationError(Exception):
    """Raised when a validly-formed request cannot be executed given the
    workflow's current state (maps to HTTP 409 Conflict at the API layer).
    """

    def __init__(self, message: str, workflow_id: uuid.UUID | None = None) -> None:
        self.workflow_id = workflow_id
        super().__init__(message)
