"""Harness-agnostic request and result models for the Engineering Agent.

Nothing here is specific to OpenCode (or any other coding tool). Harness-specific
extras travel in ``CodingResult.raw_metadata`` so the core fields stay generic.
``CodingTask`` carries configuration only (model and provider *names*), never
credentials; harnesses read their own secrets from the environment.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)


class CodingStatus(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    NO_CHANGES = "NO_CHANGES"


class FailureCategory(StrEnum):
    """Aligned with the failure categories of FR-19 where they apply."""

    TIMEOUT = "TIMEOUT"
    MODEL_FAILURE = "MODEL_FAILURE"
    INVALID_RESULT = "INVALID_RESULT"
    DOCKER_FAILURE = "DOCKER_FAILURE"
    COMMAND_FAILURE = "COMMAND_FAILURE"
    NO_CHANGES = "NO_CHANGES"
    UNKNOWN = "UNKNOWN"


# TIMEOUT and NO_CHANGES statuses are single-category; FAILED takes any other category.
_STATUS_CATEGORY: dict[CodingStatus, FailureCategory] = {
    CodingStatus.TIMEOUT: FailureCategory.TIMEOUT,
    CodingStatus.NO_CHANGES: FailureCategory.NO_CHANGES,
}


class RepositoryMetadata(_Strict):
    """Which repository the task runs in (names only: no URLs with credentials, no paths)."""

    name: str = Field(min_length=1)
    base_branch: str | None = None
    # Assigned by the system; the coding agent never creates or switches branches.
    feature_branch: str | None = None
    # Best-effort, from marker files such as pyproject.toml or package.json.
    languages: list[str] = Field(default_factory=list)


class CodingAttachment(BaseModel):
    """A file of the request, handed to the coding tool as it is. Not stripped like the other
    models: the bytes must stay exactly what was stored."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: A bare file name that is safe as a path part and as a command argument.
    filename: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,119}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content: bytes = Field(min_length=1, repr=False)


class CodingTask(_Strict):
    """Everything a coding harness needs to implement one story iteration.

    ``instructions`` is the complete rendered prompt (story, acceptance criteria, design,
    feedback, rules, repository material); the other fields identify and bound the run
    and carry the structured parts a Reviewer or the orchestrator needs. Configuration
    only: no credentials, no environment.
    """

    task_id: str = Field(min_length=1)
    workflow_id: str = Field(min_length=1)
    # Human-readable ids ("US-001", "DS-001"); artefact lineage ids are in the manifest.
    story_id: str = Field(min_length=1)
    design_id: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=1)
    # Points at the design artefact version embedded in ``instructions`` ("artefact:<id>@v<n>").
    design_spec_ref: str = Field(min_length=1)
    repository_metadata: RepositoryMetadata | None = None
    # Lineage id of the persisted ENGINEERING_TASK artefact recording what was sent.
    context_manifest_id: str | None = None
    # Latest review's actionable items only; empty on the first iteration.
    previous_review_feedback: list[str] = Field(default_factory=list)
    iteration: int = Field(default=1, ge=1)
    model: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    timeout_seconds: int = Field(gt=0)
    validation_commands: list[str] = Field(default_factory=list)
    # The request's files. Left out of every dump and of the published schema, which describes
    # the recorded task: that names them (in its instructions and its record) and never holds
    # their bytes.
    attachments: SkipJsonSchema[list[CodingAttachment]] = Field(
        default_factory=list, exclude=True, repr=False
    )


class CodingResult(_Strict):
    """Normalised outcome of one harness run; failures are values, not exceptions."""

    status: CodingStatus
    failure_category: FailureCategory | None = None
    failure_reason: str | None = None
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    started_at: AwareDatetime
    ended_at: AwareDatetime
    duration_seconds: float = Field(ge=0)
    changed_files: list[str] = Field(default_factory=list)
    model: str
    provider: str
    # Not every harness reports these.
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    harness_name: str = Field(min_length=1)
    # Escape hatch for harness-specific extras; core consumers must not rely on it.
    raw_metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.ended_at < self.started_at:
            raise ValueError("ended_at must not be before started_at")
        if self.status is CodingStatus.SUCCESS:
            if self.failure_category is not None or self.failure_reason is not None:
                raise ValueError("a SUCCESS result must not carry a failure category or reason")
            return self
        if self.failure_category is None:
            raise ValueError(f"a {self.status} result requires a failure_category")
        expected = _STATUS_CATEGORY.get(self.status)
        if expected is not None and self.failure_category is not expected:
            raise ValueError(f"a {self.status} result requires failure_category {expected}")
        if expected is None and self.failure_category in _STATUS_CATEGORY.values():
            raise ValueError(f"failure_category {self.failure_category} requires its own status")
        return self

    @property
    def succeeded(self) -> bool:
        return self.status is CodingStatus.SUCCESS


def failed_result(
    task: CodingTask,
    *,
    harness_name: str,
    category: FailureCategory,
    reason: str,
    status: CodingStatus = CodingStatus.FAILED,
    started_at: datetime | None = None,
    ended_at: datetime | None = None,
    **fields: Any,
) -> CodingResult:
    """Build a non-success ``CodingResult`` for ``task`` (shared by harnesses and the agent)."""
    ended = ended_at or datetime.now(UTC)
    started = started_at or ended
    return CodingResult(
        status=status,
        failure_category=category,
        failure_reason=reason,
        started_at=started,
        ended_at=ended,
        duration_seconds=(ended - started).total_seconds(),
        model=task.model,
        provider=task.provider,
        harness_name=harness_name,
        **fields,
    )
