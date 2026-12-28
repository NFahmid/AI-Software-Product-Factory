"""Categorised errors of the Draft merge request step.

Every failure of the step is one ``MergeRequestError`` carrying a ``MrFailureCategory``. Only the
transient categories (a rate limit, a timeout, a network error) are retryable, and the GitLab
client has already retried those under the retry policy before the step sees them; every other
category is final until something about the workflow, the policy or GitLab's side changes.
"""

from __future__ import annotations

import enum
from typing import Any

from gtaf_factory.factory_common.redaction import default_redactor


class MrFailureCategory(enum.StrEnum):
    # the pre-creation gate
    INVALID_WORKFLOW_STATE = "INVALID_WORKFLOW_STATE"
    CI_GATE_NOT_PASSED = "CI_GATE_NOT_PASSED"
    REVIEW_NOT_PASSED = "REVIEW_NOT_PASSED"
    INPUT_ARTEFACT_ERROR = "INPUT_ARTEFACT_ERROR"
    INVALID_BRANCH_NAME = "INVALID_BRANCH_NAME"
    BRANCH_NOT_FOUND = "BRANCH_NOT_FOUND"
    BRANCH_HEAD_MISMATCH = "BRANCH_HEAD_MISMATCH"
    NO_COMMITS_AHEAD = "NO_COMMITS_AHEAD"
    # the target branch
    TARGET_BRANCH_MISSING_CONFIG = "TARGET_BRANCH_MISSING_CONFIG"
    TARGET_BRANCH_MISMATCH = "TARGET_BRANCH_MISMATCH"
    TARGET_BRANCH_NOT_ALLOWED = "TARGET_BRANCH_NOT_ALLOWED"
    TARGET_BRANCH_BEHIND = "TARGET_BRANCH_BEHIND"
    # creating it
    DUPLICATE_MR_CONFLICT = "DUPLICATE_MR_CONFLICT"
    MR_NOT_DRAFT = "MR_NOT_DRAFT"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    FORBIDDEN_ACTION = "FORBIDDEN_ACTION"
    # GitLab (names follow ``gtaf_factory.integrations.gitlab.errors.FailureCategory``)
    GITLAB_AUTH_FAILURE = "GITLAB_AUTH_FAILURE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    REPOSITORY_NOT_FOUND = "REPOSITORY_NOT_FOUND"
    GIT_CONFLICT = "GIT_CONFLICT"
    INVALID_INPUT = "INVALID_INPUT"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    NETWORK_ERROR = "NETWORK_ERROR"
    GITLAB_ERROR = "GITLAB_ERROR"


#: Only these are worth trying again (the GitLab client already did, under the retry policy).
RETRYABLE_MR_CATEGORIES: frozenset[MrFailureCategory] = frozenset(
    {MrFailureCategory.RATE_LIMITED, MrFailureCategory.TIMEOUT, MrFailureCategory.NETWORK_ERROR}
)

#: Where in the step the failure happened: the gate and target checks come first and say the
#: workflow is not ready; ``create`` and ``record`` are technical failures.
STAGE_GATE = "gate"
STAGE_TARGET = "target"
STAGE_CREATE = "create"
STAGE_RECORD = "record"


class MergeRequestError(Exception):
    """The Draft merge request could not be created (or the workflow is not ready for it).

    The workflow keeps the state it was in. ``message`` and ``details`` are redacted.
    """

    def __init__(
        self,
        category: MrFailureCategory,
        message: str,
        *,
        stage: str = STAGE_GATE,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.category = category
        self.stage = stage
        self.message = default_redactor.redact(message)
        self.details: dict[str, Any] = default_redactor.redact_obj(details or {})
        super().__init__(f"[{category.value}] {self.message}")

    @property
    def retryable(self) -> bool:
        return self.category in RETRYABLE_MR_CATEGORIES
