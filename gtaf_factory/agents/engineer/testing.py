"""``FakeCodingHarness``: a configurable harness for tests, with no model calls."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
    failed_result,
)

_DEFAULT_CATEGORY = {
    CodingStatus.TIMEOUT: FailureCategory.TIMEOUT,
    CodingStatus.NO_CHANGES: FailureCategory.NO_CHANGES,
}


class FakeCodingHarness(CodingHarness):
    """Returns a canned outcome and records every call it receives.

    Pass ``result`` to return an exact ``CodingResult``; otherwise one is built from
    ``status`` (and ``failure_category`` / ``failure_reason`` for failures).
    """

    name: ClassVar[str] = "fake"

    def __init__(
        self,
        status: CodingStatus = CodingStatus.SUCCESS,
        *,
        failure_category: FailureCategory | None = None,
        failure_reason: str | None = None,
        changed_files: list[str] | None = None,
        result: CodingResult | None = None,
    ) -> None:
        self._status = status
        self._failure_category = failure_category
        self._failure_reason = failure_reason
        self._changed_files = ["src/feature.py"] if changed_files is None else changed_files
        self._result = result
        self.calls: list[tuple[CodingTask, Path]] = []

    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        self.calls.append((task, workspace))
        if self._result is not None:
            return self._result
        if self._status is CodingStatus.SUCCESS:
            ended = datetime.now(UTC)
            return CodingResult(
                status=CodingStatus.SUCCESS,
                exit_code=0,
                started_at=ended - timedelta(seconds=1),
                ended_at=ended,
                duration_seconds=1.0,
                changed_files=list(self._changed_files),
                model=task.model,
                provider=task.provider,
                harness_name=self.name,
            )
        category = self._failure_category or _DEFAULT_CATEGORY.get(
            self._status, FailureCategory.UNKNOWN
        )
        return failed_result(
            task,
            harness_name=self.name,
            status=self._status,
            category=category,
            reason=self._failure_reason or f"fake harness configured to return {self._status}",
        )
