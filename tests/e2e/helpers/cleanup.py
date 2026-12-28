"""TEST-ONLY cleanup of the branches and merge requests a test run created.

Tracks exactly the names the current run's ``PipelineResult`` reported and removes
only those. Failures are never swallowed: they are collected as leftovers so the test
fails loudly and the report lists what must be removed by hand.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import gitlab

from gtaf_factory.engineering.models import PipelineResult
from tests.e2e.helpers.gitlab_probe import Probe

LEFTOVER_REPORT_DIR = Path("reports") / "smoke"


@dataclass
class E2ECleanup:
    probe: Probe
    branches: list[str] = field(default_factory=list)
    mr_iids: list[int] = field(default_factory=list)
    leftovers: list[str] = field(default_factory=list)

    def track_result(self, result: PipelineResult) -> None:
        if result.branch and any(a.kind == "branch" for a in result.leftover_artifacts):
            self.track_branch(result.branch)
        if result.merge_request is not None:
            self.track_mr(result.merge_request.iid)

    def track_branch(self, name: str) -> None:
        if name not in self.branches:
            self.branches.append(name)

    def track_mr(self, iid: int) -> None:
        if iid not in self.mr_iids:
            self.mr_iids.append(iid)

    def run(self) -> list[str]:
        for iid in self.mr_iids:
            try:
                self.probe.close_mr(iid)
            except (gitlab.exceptions.GitlabError, RuntimeError) as exc:
                self.leftovers.append(f"merge request !{iid}: {type(exc).__name__}")
        for name in self.branches:
            try:
                if self.probe.branch_sha(name) is not None:
                    self.probe.delete_branch(name)
            except (gitlab.exceptions.GitlabError, RuntimeError) as exc:
                self.leftovers.append(f"branch {name}: {type(exc).__name__}")
        if self.leftovers:
            self._write_report()
        return self.leftovers

    def _write_report(self) -> None:
        LEFTOVER_REPORT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        path = LEFTOVER_REPORT_DIR / f"cleanup-leftovers-{stamp}.json"
        path.write_text(
            json.dumps({"leftovers": self.leftovers}, indent=2) + "\n", encoding="utf-8"
        )
