"""Reviewer Agent orchestration errors, each carrying a failure category.

The category is the machine-readable "why" (FR-19 style); the message is for humans. None of
these leave the workflow in a different state than they found it: the review service performs no
state transitions (the review graph node decides what a failed review means).
"""

from __future__ import annotations

import enum
import uuid
from typing import Any

from gtaf_factory.validation_engine.gate import GateDecision


class ReviewFailureCategory(enum.StrEnum):
    # The review was refused before any model call (fail closed).
    CI_GATE_NOT_PASSED = "CI_GATE_NOT_PASSED"
    INVALID_WORKFLOW_STATE = "INVALID_WORKFLOW_STATE"
    # The Reviewer would not be independent of the Engineering run (policy, never retried).
    INDEPENDENCE_POLICY_VIOLATION = "INDEPENDENCE_POLICY_VIOLATION"
    # The inputs of the review could not be assembled.
    INPUT_ARTEFACT_ERROR = "INPUT_ARTEFACT_ERROR"
    DIFF_UNAVAILABLE = "DIFF_UNAVAILABLE"
    # The model call failed (names as in the retry policy; none of them is retried here).
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    LLM_API_ERROR = "LLM_API_ERROR"
    # The model's output failed after the schema-correction retries.
    INVALID_OUTPUT = "INVALID_OUTPUT"  # not JSON, wrong types, bad enum value, extra fields
    GUARDRAIL_VIOLATION = "GUARDRAIL_VIOLATION"  # schema-valid but inconsistent or forbidden


class ReviewError(Exception):
    """Base class: a review that was not produced. ``category`` says why."""

    def __init__(
        self,
        message: str,
        category: ReviewFailureCategory,
        workflow_id: uuid.UUID,
        iteration: int | None = None,
    ) -> None:
        self.category = category
        self.workflow_id = workflow_id
        self.iteration = iteration
        super().__init__(message)


class ReviewNotAllowedError(ReviewError):
    """The review may not run now: the CI gate did not pass, or the workflow is in the wrong
    state. ``decision`` is the CI gate's decision when the gate was the reason."""

    def __init__(
        self,
        message: str,
        category: ReviewFailureCategory,
        workflow_id: uuid.UUID,
        iteration: int | None = None,
        decision: GateDecision | None = None,
    ) -> None:
        self.decision = decision
        super().__init__(message, category, workflow_id, iteration)


class ReviewInputError(ReviewError):
    """A review input is missing, belongs to another workflow, fails its schema or does not
    match another input (for example a diff whose head is not the engineering run's commit).

    ``retryable`` is True only when the cause is transient (a GitLab rate limit, timeout or
    network error while fetching the diff); ``reason`` is the diff source's own reason code.
    ``details`` is the redacted evidence of the cause (for a diff: the git command, its exit code
    and the end of its error output), stored with the failure so a person can see why.
    """

    def __init__(
        self,
        message: str,
        category: ReviewFailureCategory,
        workflow_id: uuid.UUID,
        iteration: int | None = None,
        *,
        retryable: bool = False,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.retryable = retryable
        self.reason = reason
        self.details = dict(details or {})
        super().__init__(message, category, workflow_id, iteration)


class ReviewGenerationFailedError(ReviewError):
    """The model did not produce an acceptable review within the attempt limit (or the provider
    call failed). ``errors`` are the last attempt's validation errors or guardrail violations."""

    def __init__(
        self,
        message: str,
        category: ReviewFailureCategory,
        workflow_id: uuid.UUID,
        iteration: int | None,
        attempts: int,
        errors: list[dict[str, Any]] | None = None,
        *,
        retry_after: float | None = None,
        transient: bool = True,
    ) -> None:
        self.attempts = attempts
        self.errors = errors or []
        # The provider's Retry-After hint (seconds), and whether a retry can cure the cause: a
        # rejected API key cannot be cured by asking again.
        self.retry_after = retry_after
        self.transient = transient
        super().__init__(message, category, workflow_id, iteration)
