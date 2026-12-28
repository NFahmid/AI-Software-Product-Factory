"""Domain exceptions for PM Agent orchestration."""

import uuid

from gtaf_factory.orchestrator.validation import ValidationResult


class WorkflowNotFoundError(Exception):
    """Raised when the PM Agent is run against a nonexistent workflow."""

    def __init__(self, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(f"Workflow not found: {workflow_id}")


class InvalidWorkflowStateError(Exception):
    """Raised when the PM Agent is run against a workflow not ready for it.

    The PM Agent only runs while the workflow is in (or can be moved
    into) ``PM_RUNNING`` — see ``gtaf_factory.orchestrator.state_machine.transitions``.
    """

    def __init__(self, message: str, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(message)


class PMGenerationFailedError(Exception):
    """Raised when the PM Agent exhausts its bounded retry budget.

    Carries the last ``ValidationResult`` (or malformed-JSON detail) so
    the caller/API layer can surface actionable errors rather than a bare
    failure: an invalid model response must produce actionable
    validation errors.
    """

    def __init__(
        self,
        message: str,
        attempts: int,
        opportunity_errors: ValidationResult | None,
        user_story_errors: ValidationResult | None,
        category: str = "SCHEMA_VALIDATION",
        *,
        paused: bool = False,
    ) -> None:
        # ``category`` is a retry-policy name: SCHEMA_VALIDATION for output that never validated,
        # RATE_LIMITED / TIMEOUT / LLM_API_ERROR for a provider that never answered.
        # ``paused``: the cause was temporary, so the workflow was left in PM_RUNNING (resumable,
        # ``gtaf_factory.orchestrator.transient``) instead of being moved to FAILED.
        self.category = category
        self.paused = paused
        self.attempts = attempts
        self.opportunity_errors = opportunity_errors
        self.user_story_errors = user_story_errors
        super().__init__(message)
