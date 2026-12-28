"""Typed errors and failure categories for the GitLab integration.

Every public ``GitLabService`` method raises only ``GitLabIntegrationError``
subclasses. Messages and ``details`` are passed through the redaction layer at
construction time, so a secret can never be carried by an exception.
"""

from __future__ import annotations

import enum
from typing import Any

from gtaf_factory.integrations.gitlab.redaction import default_redactor


class FailureCategory(enum.StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    GITLAB_AUTH_FAILURE = "GITLAB_AUTH_FAILURE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    REPOSITORY_NOT_FOUND = "REPOSITORY_NOT_FOUND"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    BRANCH_ALREADY_EXISTS = "BRANCH_ALREADY_EXISTS"
    NO_CHANGES = "NO_CHANGES"
    GIT_CONFLICT = "GIT_CONFLICT"
    GIT_COMMAND_FAILED = "GIT_COMMAND_FAILED"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"


RETRYABLE_CATEGORIES: frozenset[FailureCategory] = frozenset(
    {FailureCategory.RATE_LIMITED, FailureCategory.TIMEOUT, FailureCategory.NETWORK_ERROR}
)


class GitLabIntegrationError(Exception):
    """Base class. ``message`` and ``details`` are always redacted."""

    default_category: FailureCategory = FailureCategory.GIT_COMMAND_FAILED

    def __init__(
        self,
        message: str,
        *,
        category: FailureCategory | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.category: FailureCategory = category or self.default_category
        self.retryable: bool = self.category in RETRYABLE_CATEGORIES
        self.message: str = default_redactor.redact(message)
        self.details: dict[str, Any] = default_redactor.redact_obj(details or {})
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"[{self.category.value}] {self.message}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category.value,
            "retryable": self.retryable,
            "message": self.message,
            "details": self.details,
        }


class InvalidInputError(GitLabIntegrationError):
    default_category = FailureCategory.INVALID_INPUT


class ConfigurationError(InvalidInputError):
    """Missing or invalid GitLab integration configuration."""


class AuthenticationFailedError(GitLabIntegrationError):
    default_category = FailureCategory.GITLAB_AUTH_FAILURE


class PermissionDeniedError(GitLabIntegrationError):
    default_category = FailureCategory.PERMISSION_DENIED


class RepositoryNotFoundError(GitLabIntegrationError):
    default_category = FailureCategory.REPOSITORY_NOT_FOUND


class PolicyViolationError(GitLabIntegrationError):
    default_category = FailureCategory.POLICY_VIOLATION


class BranchAlreadyExistsError(GitLabIntegrationError):
    default_category = FailureCategory.BRANCH_ALREADY_EXISTS


class NoChangesError(GitLabIntegrationError):
    default_category = FailureCategory.NO_CHANGES


class GitConflictError(GitLabIntegrationError):
    default_category = FailureCategory.GIT_CONFLICT


class GitCommandFailedError(GitLabIntegrationError):
    default_category = FailureCategory.GIT_COMMAND_FAILED


class RateLimitedError(GitLabIntegrationError):
    default_category = FailureCategory.RATE_LIMITED

    def __init__(
        self,
        message: str,
        *,
        retry_after: float | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.retry_after = retry_after
        merged = dict(details or {})
        if retry_after is not None:
            merged["retry_after_seconds"] = retry_after
        super().__init__(message, details=merged)


class GitLabTimeoutError(GitLabIntegrationError):
    default_category = FailureCategory.TIMEOUT


class NetworkError(GitLabIntegrationError):
    default_category = FailureCategory.NETWORK_ERROR


_CATEGORY_TO_CLASS: dict[FailureCategory, type[GitLabIntegrationError]] = {
    FailureCategory.INVALID_INPUT: InvalidInputError,
    FailureCategory.GITLAB_AUTH_FAILURE: AuthenticationFailedError,
    FailureCategory.PERMISSION_DENIED: PermissionDeniedError,
    FailureCategory.REPOSITORY_NOT_FOUND: RepositoryNotFoundError,
    FailureCategory.POLICY_VIOLATION: PolicyViolationError,
    FailureCategory.BRANCH_ALREADY_EXISTS: BranchAlreadyExistsError,
    FailureCategory.NO_CHANGES: NoChangesError,
    FailureCategory.GIT_CONFLICT: GitConflictError,
    FailureCategory.GIT_COMMAND_FAILED: GitCommandFailedError,
    FailureCategory.RATE_LIMITED: RateLimitedError,
    FailureCategory.TIMEOUT: GitLabTimeoutError,
    FailureCategory.NETWORK_ERROR: NetworkError,
}


def error_for(
    category: FailureCategory,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> GitLabIntegrationError:
    """Build the subclass matching ``category``."""
    return _CATEGORY_TO_CLASS[category](message, details=details)
