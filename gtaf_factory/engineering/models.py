"""Typed request and result models for the controlled-change pipeline.

Nothing here can carry a credential: results hold ids, SHAs, counts and redacted
text only, and ``gtaf_factory.engineering.secret_scan`` re-checks the serialised form.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

STORY_ID_RE = re.compile(r"US-[0-9]{3,6}")
# Doubles as the workspace directory and sandbox run-id shape; leaves room for the
# "-modify" / "-validate" suffixes inside the sandbox's 64-character limit.
RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,39}")
WORKFLOW_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,63}")
DEFAULT_VALIDATION_COMMAND: tuple[str, ...] = ("pytest", "-q", "-p", "no:cacheprovider")

ChangeMode = Literal["append_test", "append_line"]
StepStatus = Literal["ok", "failed", "skipped"]
Verdict = Literal["PASS", "FAIL"]


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def new_run_id() -> str:
    return f"run-{secrets.token_hex(5)}"


class ChangeSpec(_Strict):
    """Which built-in, scripted edit the (stand-in) agent step applies."""

    mode: ChangeMode = "append_test"
    target_file: str = "test_app.py"

    @field_validator("target_file")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        parts = value.split("/")
        if (
            not value
            or value.startswith(("/", "-"))
            or "\\" in value
            or any(ch in value for ch in "\x00\r\n")
            or any(part in {"", ".", ".."} for part in parts)
            or any(part.casefold() == ".git" for part in parts)
        ):
            raise ValueError("target_file must be a plain relative path inside the repository")
        return value


class ControlledChangeRequest(_Strict):
    workflow_id: str
    run_id: str = Field(default_factory=new_run_id)
    story_id: str
    title: str = Field(min_length=1, max_length=120)
    change: ChangeSpec = Field(default_factory=ChangeSpec)
    validation_command: list[str] | None = Field(
        default_factory=lambda: list(DEFAULT_VALIDATION_COMMAND)
    )
    expected_paths: frozenset[str] | None = None
    if_branch_exists: Literal["fail", "reuse"] = "fail"
    create_draft_mr: bool = True
    require_validation_pass: bool = True
    keep_workspace: bool = False
    # May only tighten the policy's validation timeout (checked against the runner's policy).
    sandbox_timeout_seconds: int | None = Field(default=None, gt=0)

    @field_validator("workflow_id")
    @classmethod
    def _workflow_id(cls, value: str) -> str:
        if not WORKFLOW_ID_RE.fullmatch(value):
            raise ValueError("workflow_id must match ^[A-Za-z0-9][A-Za-z0-9_\\-]{0,63}$")
        return value

    @field_validator("run_id")
    @classmethod
    def _run_id(cls, value: str) -> str:
        if not RUN_ID_RE.fullmatch(value):
            raise ValueError("run_id must match ^[A-Za-z0-9][A-Za-z0-9_\\-]{0,39}$")
        return value

    @field_validator("story_id")
    @classmethod
    def _story_id(cls, value: str) -> str:
        if not STORY_ID_RE.fullmatch(value):
            raise ValueError("story_id must match US-<3 to 6 digits>")
        return value

    @field_validator("validation_command")
    @classmethod
    def _validation_command(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (not value or not all(isinstance(a, str) for a in value)):
            raise ValueError("validation_command must be a non-empty list of strings or None")
        return value


class StepRecord(_Strict):
    name: str
    status: StepStatus
    started_at: datetime
    duration_seconds: float
    key_ids: dict[str, str] = Field(default_factory=dict)
    error_category: str | None = None
    error_message: str | None = None


class SandboxRunSummary(_Strict):
    step: str
    status: str
    exit_code: int | None
    duration_seconds: float
    image_id: str
    network_mode: str
    git_read_only: bool
    container_id: str
    container_name: str
    container_removed: bool
    limits: dict[str, Any]
    stdout_truncated: bool
    stderr_truncated: bool
    output_tail: str = ""


class IntegritySummary(_Strict):
    clean: bool
    files_scanned: int = 0
    findings: list[dict[str, str]] = Field(default_factory=list)


class FileChange(_Strict):
    path: str
    status: str
    additions: int
    deletions: int


class DiffSummary(_Strict):
    base_sha: str
    head_sha: str
    files: list[FileChange]
    additions: int
    deletions: int


class MergeRequestSummary(_Strict):
    iid: int
    url: str
    state: str
    draft: bool
    title: str
    first_call_reused: bool
    second_call_iid: int | None = None
    idempotent: bool = False


class ValidationSummary(_Strict):
    status: Literal["passed", "failed", "skipped"]
    command: list[str] = Field(default_factory=list)
    exit_code: int | None = None
    passed: int | None = None
    failed: int | None = None
    errors: int | None = None
    new_test_passed: bool | None = None


class LeftoverArtifact(_Strict):
    kind: Literal["branch", "merge_request", "workspace", "container"]
    ref: str
    detail: str = ""


# Criteria a PASS needs. ``None`` means "not applicable for this request" and does not
# block a PASS; a missing or False entry always does.
REQUIRED_CRITERIA: tuple[str, ...] = (
    "base_sha_unchanged",
    "branch_on_remote_matches_commit",
    "diff_is_exactly_expected",
    "commit_has_trailers_and_bot_author",
    "validation_passed",
    "integrity_clean",
    "containers_removed",
)
OPTIONAL_CRITERIA: tuple[str, ...] = ("draft_mr_open_and_idempotent", "workspace_removed")


class PipelineResult(BaseModel):
    """JSON-serialisable outcome. ``verdict`` is derived, never assigned."""

    model_config = ConfigDict(extra="forbid")

    workflow_id: str
    run_id: str
    story_id: str
    change_mode: str
    branch: str | None = None
    base_branch: str | None = None
    base_sha_before: str | None = None
    base_sha_after: str | None = None
    commit_sha: str | None = None
    remote_branch_sha: str | None = None
    commit_trailers: dict[str, str] = Field(default_factory=dict)
    commit_author: str | None = None
    diff: DiffSummary | None = None
    merge_request: MergeRequestSummary | None = None
    sandbox_runs: list[SandboxRunSummary] = Field(default_factory=list)
    integrity: IntegritySummary | None = None
    validation: ValidationSummary | None = None
    policy_hash: str | None = None
    steps: list[StepRecord] = Field(default_factory=list)
    failed_step: str | None = None
    error_category: str | None = None
    error_rule_id: str | None = None
    error_message: str | None = None
    error_details: dict[str, Any] = Field(default_factory=dict)
    pushed: bool = False
    criteria: dict[str, bool | None] = Field(default_factory=dict)
    leftover_artifacts: list[LeftoverArtifact] = Field(default_factory=list)
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def verdict(self) -> Verdict:
        return compute_verdict(self.failed_step, self.criteria)


def compute_verdict(failed_step: str | None, criteria: dict[str, bool | None]) -> Verdict:
    if failed_step is not None:
        return "FAIL"
    if any(criteria.get(name) is not True for name in REQUIRED_CRITERIA):
        return "FAIL"
    if any(criteria.get(name, None) is False for name in OPTIONAL_CRITERIA):
        return "FAIL"
    if any(name not in criteria for name in OPTIONAL_CRITERIA):
        return "FAIL"
    return "PASS"
