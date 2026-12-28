"""Domain exceptions for the checkpoint service."""

import uuid


class WorkflowNotFoundError(Exception):
    """Raised when a checkpoint operation references a nonexistent workflow."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow not found: {workflow_id}")


class NoResumableCheckpointError(Exception):
    """Raised when a workflow has no VALID checkpoint to resume from.

    A clear, distinct exception rather than returning None, so the API
    layer can map this to a specific error response instead of a generic
    404/500: a workflow with no resumable checkpoint gets a clear error
    rather than being silently restarted.
    """

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow has no resumable checkpoint: {workflow_id}")
