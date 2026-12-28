"""Typed sandbox infrastructure errors.

Infrastructure problems (bad spec, policy rejection, Docker unavailable, a
docker CLI call failing or hanging) raise ``SandboxError``. Outcomes of the
sandboxed command itself (non-zero exit, timeout, OOM, disk limit) are *not*
errors: they are returned in ``SandboxResult``.

Category names match ``gtaf_factory.integrations.gitlab.errors.FailureCategory`` where the
two overlap (``INVALID_INPUT``, ``POLICY_VIOLATION``, ``TIMEOUT``).
"""

from __future__ import annotations

import enum
from typing import Any

from gtaf_factory.factory_common.redaction import default_redactor


class SandboxFailureCategory(enum.StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    DOCKER_UNAVAILABLE = "DOCKER_UNAVAILABLE"
    IMAGE_NOT_FOUND = "IMAGE_NOT_FOUND"
    DOCKER_FAILURE = "DOCKER_FAILURE"
    TIMEOUT = "TIMEOUT"


RETRYABLE_CATEGORIES: frozenset[SandboxFailureCategory] = frozenset(
    {
        SandboxFailureCategory.DOCKER_UNAVAILABLE,
        SandboxFailureCategory.DOCKER_FAILURE,
        SandboxFailureCategory.TIMEOUT,
    }
)


class SandboxError(Exception):
    """``message`` and ``details`` are redacted at construction."""

    def __init__(
        self,
        category: SandboxFailureCategory,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.category = category
        self.retryable = category in RETRYABLE_CATEGORIES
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


def invalid_input(message: str, **details: Any) -> SandboxError:
    return SandboxError(SandboxFailureCategory.INVALID_INPUT, message, details=details)


def policy_violation(message: str, **details: Any) -> SandboxError:
    return SandboxError(SandboxFailureCategory.POLICY_VIOLATION, message, details=details)


def docker_failure(message: str, **details: Any) -> SandboxError:
    return SandboxError(SandboxFailureCategory.DOCKER_FAILURE, message, details=details)
