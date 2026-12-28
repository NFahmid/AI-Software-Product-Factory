"""In-memory results of a validation run.

The status and failure-category enums are defined once, in ``gtaf_factory.schemas.ci_result`` (the schema
of the stored ``CI_RESULT`` artefact), and re-exported here. Building the artefact from these
results is ``gtaf_factory.validation_engine.ci_result``; this module persists nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus, CiFailureCategory, RunStatus

__all__ = [
    "CheckKind",
    "CheckResult",
    "CheckStatus",
    "CiFailureCategory",
    "RunStatus",
    "ValidationRunResult",
]


class CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    kind: CheckKind = CheckKind.OTHER
    command: str
    required: bool
    working_directory: str = "."
    timeout_seconds: int
    status: CheckStatus
    exit_code: int | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_seconds: float = 0.0
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False  # cut by the sandbox's own output limit
    stderr_truncated: bool = False
    # None for a pass. For a skipped check: why it was skipped.
    failure_category: CiFailureCategory | None = None
    failure_reason: str | None = None
    # Optional checks that did not pass: whether the same check also fails on the untouched base
    # commit (``validation_engine.baseline``). None: not known.
    fails_on_base: bool | None = None
    base_commit: str | None = None

    @property
    def passed(self) -> bool:
        return self.status is CheckStatus.PASSED


class ValidationRunResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: RunStatus
    checks: list[CheckResult]
    started_at: datetime
    ended_at: datetime
    duration_seconds: float
    #: Structured findings of the UI consistency host check (``UiFinding`` dicts).
    ui_findings: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status is RunStatus.PASSED

    @property
    def required_failures(self) -> list[str]:
        """Names of required checks that did not pass (failed, timed out, rejected, skipped...)."""
        return [c.name for c in self.checks if c.required and not c.passed]
