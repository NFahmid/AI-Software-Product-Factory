"""Domain exceptions for the agent execution service."""

import uuid


class WorkflowNotFoundError(Exception):
    """Raised when an agent-execution operation references a nonexistent workflow."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow not found: {workflow_id}")


class AgentExecutionNotFoundError(Exception):
    """Raised when a referenced agent execution row does not exist."""

    def __init__(self, execution_id: uuid.UUID) -> None:
        self.execution_id = execution_id
        super().__init__(f"Agent execution not found: {execution_id}")
