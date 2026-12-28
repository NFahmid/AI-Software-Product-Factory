"""CI result artefact schema (SRS FR-10, FR-15, FR-20; artefact type ``CI_RESULT``).

One CI result records one run of the repository's deterministic checks (install, lint, test,
build) against the code an engineering run produced. It is a fact, not an opinion: no model,
provider or prompt version is involved, and nothing downstream may override it.

The model below is the single source of truth. ``schemas/ci_result.schema.json`` is generated
from it (``python -m gtaf_factory.validation_engine.schema_export``) and a test fails when the two drift.

Logs are capped inside this artefact (head and tail kept, truncation always explicit, original
size recorded); the full redacted logs live in a separate artefact referenced by
``full_logs_artefact_id``.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from gtaf_factory.schemas.base import ArtefactContentModel

CI_RESULT_SCHEMA = "ci-result/2"
CI_LOGS_SCHEMA = "ci-result-logs/1"
#: The host check that judges whether a change looks like the rest of the project.
UI_CHECK_NAME = "ui-consistency"
#: The host check that renders the changed pages and compares them with the product.
VISUAL_CHECK_NAME = "ui-visual"


class CheckStatus(enum.StrEnum):
    PASSED = "passed"
    FAILED = "failed"  # the command ran and exited non-zero
    TIMED_OUT = "timed_out"
    SKIPPED = "skipped"  # never started because an earlier check ended the run
    REJECTED = "rejected"  # disallowed by policy; no container was created
    ERROR = "error"  # the sandbox itself failed: says nothing about the code under test


class RunStatus(enum.StrEnum):
    PASSED = "passed"  # every required check passed
    FAILED = "failed"  # at least one required check did not pass
    ERROR = "error"  # a check could not be run at all, so the run proves nothing


class CheckKind(enum.StrEnum):
    """What a check is for; drives the failure category and, later, the blocking rules."""

    INSTALL = "install"
    LINT = "lint"
    TEST = "test"
    BUILD = "build"
    OTHER = "other"


class CiFailureCategory(enum.StrEnum):
    """Why a check did not pass. Aligned with FR-19 and ``EngineeringCategory`` where they overlap.

    ``INSTALL_FAILURE``, ``LINT_FAILURE``, ``TEST_FAILURE`` and ``BUILD_FAILURE`` are the checks
    that ran and failed, by ``CheckKind``; ``COMMAND_FAILURE`` is any other check that failed.
    ``RESOURCE_LIMIT`` (killed for memory or disk) is kept apart from ``DOCKER_FAILURE``: the
    code under test caused it, and the engineering agent can fix it.
    """

    INSTALL_FAILURE = "INSTALL_FAILURE"
    LINT_FAILURE = "LINT_FAILURE"
    TEST_FAILURE = "TEST_FAILURE"
    BUILD_FAILURE = "BUILD_FAILURE"
    COMMAND_FAILURE = "COMMAND_FAILURE"
    TIMEOUT = "TIMEOUT"
    POLICY_VIOLATION = "POLICY_VIOLATION"
    DOCKER_FAILURE = "DOCKER_FAILURE"
    RESOURCE_LIMIT = "RESOURCE_LIMIT"
    #: A device-test backend could not run the test (unreachable, bad credentials, quota used
    #: up). Says nothing about the code: the correction loop must not try to fix it.
    BACKEND_UNAVAILABLE = "BACKEND_UNAVAILABLE"


FAILED_CATEGORY_BY_KIND: dict[CheckKind, CiFailureCategory] = {
    CheckKind.INSTALL: CiFailureCategory.INSTALL_FAILURE,
    CheckKind.LINT: CiFailureCategory.LINT_FAILURE,
    CheckKind.TEST: CiFailureCategory.TEST_FAILURE,
    CheckKind.BUILD: CiFailureCategory.BUILD_FAILURE,
    CheckKind.OTHER: CiFailureCategory.COMMAND_FAILURE,
}


class LogExcerpt(ArtefactContentModel):
    """The stored part of one output stream. Truncation is never silent."""

    # Log text is stored exactly as captured: no whitespace stripping.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    text: str = Field(description="Redacted output; when truncated, head + marker + tail.")
    truncated: bool = Field(description="True when characters were dropped from the middle.")
    original_chars: int = Field(ge=0, description="Size of the (redacted) output before capping.")
    omitted_chars: int = Field(ge=0, description="Characters dropped from the middle (0 if none).")
    source_truncated: bool = Field(
        default=False,
        description="The sandbox had already cut this stream at its own output limit.",
    )
    redacted: bool = Field(
        default=False, description="Something secret-looking was masked or the text was withheld."
    )

    @model_validator(mode="after")
    def _consistent(self) -> LogExcerpt:
        if self.truncated != (self.omitted_chars > 0):
            raise ValueError("truncated must be true exactly when omitted_chars > 0")
        return self


class CheckOutcome(ArtefactContentModel):
    """One check of the run."""

    name: str = Field(min_length=1)
    kind: CheckKind
    command: str = Field(min_length=1)
    required: bool
    working_directory: str
    timeout_seconds: int = Field(gt=0)
    status: CheckStatus
    exit_code: int | None = None
    started_at: datetime | None = Field(default=None, description="None for a skipped check.")
    ended_at: datetime | None = None
    duration_seconds: float = Field(ge=0)
    failure_category: CiFailureCategory | None = Field(
        default=None, description="None for passed and skipped checks."
    )
    failure_reason: str | None = Field(
        default=None,
        description="Human-readable; also explains why a check was skipped. None when passed.",
    )
    stdout: LogExcerpt
    stderr: LogExcerpt
    fails_on_base: bool | None = Field(
        default=None,
        description=(
            "Optional checks that did not pass only: true when the same check also fails on the "
            "untouched base commit (a problem this change did not cause), false when it passes "
            "there (this change made it fail). Absent when not known."
        ),
    )
    base_commit: str | None = Field(
        default=None, description="The base commit ``fails_on_base`` was measured on."
    )

    @model_validator(mode="after")
    def _status_consistency(self) -> CheckOutcome:
        passed_or_skipped = self.status in (CheckStatus.PASSED, CheckStatus.SKIPPED)
        if passed_or_skipped and self.failure_category is not None:
            raise ValueError(f"a {self.status.value} check cannot have a failure_category")
        if not passed_or_skipped and self.failure_category is None:
            raise ValueError(f"a {self.status.value} check needs a failure_category")
        if self.status is not CheckStatus.PASSED and not self.failure_reason:
            raise ValueError(f"a {self.status.value} check needs a failure_reason")
        if self.status is CheckStatus.PASSED and self.exit_code not in (0, None):
            raise ValueError("a passed check must have exit code 0")
        if self.fails_on_base is not None and (self.required or passed_or_skipped):
            raise ValueError("fails_on_base is only for an optional check that did not pass")
        if (self.fails_on_base is None) != (self.base_commit is None):
            raise ValueError("fails_on_base and base_commit go together")
        return self


class CheckCounts(ArtefactContentModel):
    """Checks per status; the six per-status counts add up to ``total``."""

    total: int = Field(ge=0)
    passed: int = Field(ge=0)
    failed: int = Field(ge=0)
    timed_out: int = Field(ge=0)
    skipped: int = Field(ge=0)
    rejected: int = Field(ge=0)
    error: int = Field(ge=0)

    @model_validator(mode="after")
    def _sum(self) -> CheckCounts:
        parts = (
            self.passed + self.failed + self.timed_out + self.skipped + self.rejected + self.error
        )
        if parts != self.total:
            raise ValueError("the per-status counts must add up to total")
        return self


class OutputLimits(ArtefactContentModel):
    """The caps applied to each stream stored in this artefact."""

    max_excerpt_chars: int = Field(gt=0)
    head_chars: int = Field(ge=0)
    tail_chars: int = Field(ge=0)


class CiEnvironment(ArtefactContentModel):
    """Where the checks ran, so a result can be judged (no network means no ``npm ci``)."""

    image: str | None = Field(default=None, description="None: the sandbox's default image.")
    network_mode: str


class UiFinding(ArtefactContentModel):
    """One UI consistency violation (``gtaf_factory.factory_common.ui_check``): where, which rule, the fix."""

    rule: str = Field(min_length=1, description="UI-01 ... UI-10.")
    blocking: bool
    path: str = Field(min_length=1)
    line: int = Field(ge=0)
    message: str = Field(min_length=1)
    fix: str = Field(min_length=1)
    snippet: str = ""


class CiResultArtefact(ArtefactContentModel):
    """Content schema for a ``CI_RESULT`` artefact.

    ``ci-result/2`` adds ``ui_findings``: what the UI consistency check (a host check named
    ``ui-consistency``) found, structured, so each blocking violation reaches the Engineer with its
    fix. ``ci-result/1`` artefacts stay valid (no findings).
    """

    schema_version: Literal["ci-result/1", "ci-result/2"] = Field(
        default="ci-result/2", description="Version of this content format."
    )
    run_id: str = Field(min_length=1, description="Identifies this validation run.")
    workflow_id: str = Field(min_length=1)
    iteration: int = Field(
        ge=0, description="Engineering-review correction iteration this run validates."
    )
    source_engineering_run_id: str = Field(
        description="Lineage ID (UUID) of the ENGINEERING_RUN artefact whose code was validated."
    )
    source_engineering_run_version: int = Field(
        ge=1, description="Version of that engineering run at validation time."
    )
    status: RunStatus
    started_at: datetime
    ended_at: datetime
    duration_seconds: float = Field(ge=0)
    counts: CheckCounts
    required_checks: list[str] = Field(description="Names of the checks configured as required.")
    failed_required_checks: list[str] = Field(
        description="Required checks that did not pass (failed, timed out, rejected, skipped...)."
    )
    checks: list[CheckOutcome] = Field(min_length=1, description="In execution order.")
    output_limits: OutputLimits
    environment: CiEnvironment
    full_logs_artefact_id: str | None = Field(
        default=None, description="Lineage ID of the artefact holding the full redacted logs."
    )
    ui_findings: list[UiFinding] = Field(
        default_factory=list,
        description="UI consistency violations (blocking first); empty when none or not checked.",
    )

    @model_validator(mode="after")
    def _consistent(self) -> CiResultArtefact:
        names = [c.name for c in self.checks]
        if len(set(names)) != len(names):
            raise ValueError("check names must be unique")
        required = {c.name for c in self.checks if c.required}
        if set(self.required_checks) != required:
            raise ValueError("required_checks must list exactly the checks marked required")
        not_passed = {c.name for c in self.checks if c.required and c.status != CheckStatus.PASSED}
        if set(self.failed_required_checks) != not_passed:
            raise ValueError(
                "failed_required_checks must list the required checks that did not pass"
            )
        if self.counts.total != len(self.checks):
            raise ValueError("counts.total must equal the number of checks")
        for status in CheckStatus:
            if getattr(self.counts, status.value) != sum(c.status is status for c in self.checks):
                raise ValueError(f"counts.{status.value} does not match the checks")
        has_error = any(c.status is CheckStatus.ERROR for c in self.checks)
        expected = (
            RunStatus.ERROR if has_error else RunStatus.FAILED if not_passed else RunStatus.PASSED
        )
        if self.status is not expected:
            raise ValueError(f"status must be {expected.value} for these checks")
        return self


class CheckLog(ArtefactContentModel):
    """Full redacted output of one check (in the separate logs artefact)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    name: str
    stdout: str
    stderr: str
    stdout_source_truncated: bool = False
    stderr_source_truncated: bool = False


class CiLogsArtefact(ArtefactContentModel):
    """Content of the separate artefact holding the full redacted logs of one run."""

    schema_version: Literal["ci-result-logs/1"] = Field(default="ci-result-logs/1")
    run_id: str = Field(min_length=1)
    workflow_id: str = Field(min_length=1)
    iteration: int = Field(ge=0)
    checks: list[CheckLog]
