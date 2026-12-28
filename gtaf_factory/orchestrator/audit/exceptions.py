"""Domain exceptions for the audit service."""

import uuid


class WorkflowNotFoundError(Exception):
    """Raised when an audit event is recorded against a nonexistent workflow."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow not found: {workflow_id}")
