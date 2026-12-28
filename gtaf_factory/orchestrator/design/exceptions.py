"""Design Agent orchestration errors."""

import uuid

from gtaf_factory.orchestrator.validation.validation_models import ValidationError, ValidationResult


class DesignWorkflowError(Exception):
    """Raised when a Design run cannot use the requested workflow inputs."""

    def __init__(self, message: str, workflow_id: uuid.UUID) -> None:
        self.workflow_id = workflow_id
        super().__init__(message)


class DesignGenerationFailedError(Exception):
    """Raised after Design generation exhausts validation retries or fails."""

    def __init__(
        self,
        message: str,
        attempts: int,
        validation_errors: ValidationResult | None = None,
        category: str = "SCHEMA_VALIDATION",
        *,
        paused: bool = False,
    ) -> None:
        # A retry-policy name: SCHEMA_VALIDATION, or RATE_LIMITED / TIMEOUT / LLM_API_ERROR when
        # the provider never answered. ``paused``: the cause was temporary, so the workflow was
        # left in DESIGN_RUNNING (resumable) instead of being moved to FAILED.
        self.category = category
        self.paused = paused
        self.attempts = attempts
        self.validation_errors = validation_errors
        super().__init__(message)


class DesignReadinessCheckFailedError(Exception):
    """Raised when the deterministic DESIGN_COMPLETE -> READY_FOR_IMPLEMENTATION
    readiness gate (``gtaf_factory.orchestrator.design.readiness``) finds the stored Design
    artefact invalid against the current User Story.

    Distinct from ``DesignGenerationFailedError`` (which is raised by the
    Design Agent's own generation/validation retry loop, before any
    artefact is persisted): this is raised by a separate, additive pass
    over an *already-persisted* Design artefact, makes zero LLM calls,
    and — per the approved design — never transitions the workflow to
    ``FAILED``; the workflow is simply left at ``DESIGN_COMPLETE`` so a
    human can inspect ``errors`` and decide what to do next.
    """

    def __init__(self, message: str, errors: list[ValidationError]) -> None:
        self.errors = errors
        super().__init__(message)
