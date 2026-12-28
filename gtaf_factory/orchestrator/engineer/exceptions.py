"""Domain errors raised while assembling the Engineering context.

Each is a precondition failure the assembler reports instead of guessing: the caller (the
orchestrator) decides what to do with the workflow. Size and review-selection errors come
from ``gtaf_factory.agents.engineer.context`` (``ContextTooLargeError``, ``NoReviewFeedbackError``,
``ReviewNotActionableError``) and are re-raised unchanged.
"""

from __future__ import annotations

import uuid

from gtaf_factory.orchestrator.validation.validation_models import ValidationError


class EngineerContextError(Exception):
    """Base class for context-assembly precondition failures."""

    def __init__(self, message: str, workflow_id: uuid.UUID | None = None) -> None:
        self.workflow_id = workflow_id
        super().__init__(message)


class WorkflowNotReadyError(EngineerContextError):
    """The workflow is missing or in a state that does not allow an engineering run."""


class StoryNotApprovedError(EngineerContextError):
    """There is no human product approval (``APPROVED``) recorded for the workflow."""


class ArtefactMismatchError(EngineerContextError):
    """An artefact is missing, of the wrong type, or belongs to another workflow."""


class InvalidArtefactError(EngineerContextError):
    """A required artefact exists but fails its schema validation."""


class DesignNotReadyError(EngineerContextError):
    """The design is incomplete or inconsistent with the story (the readiness checks failed)."""

    def __init__(
        self, message: str, errors: list[ValidationError], workflow_id: uuid.UUID | None = None
    ) -> None:
        self.errors = errors
        super().__init__(message, workflow_id)
