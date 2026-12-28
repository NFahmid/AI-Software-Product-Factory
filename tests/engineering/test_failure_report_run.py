"""A failed engineering run keeps what the failure report needs: the traceback of the exception that
ended it, redacted, next to the classified failure; and the report reads back from the stored run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.failure_report import build_failure_report
from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
    failed_result,
)
from gtaf_factory.database.models.artefact import ArtefactType
from tests.engineering.failure_support import (
    FAKE_MODEL_KEY,
    artefacts_of,
    harness_failure,
    inject,
    run,
    run_artefact,
)
from tests.engineering.run_support import RunEnv, make_run_env

NO_CHANGES = harness_failure(
    "OpenCode exited 0 but the workspace is unchanged",
    FailureCategory.NO_CHANGES,
    status=CodingStatus.NO_CHANGES,
)


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


def test_a_failed_run_stores_its_traceback_and_the_report_reads_it_back(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.always("harness", NO_CHANGES)

    result = run(env)

    assert result.status == "FAILED"
    stored = run_artefact(env).content
    traceback = stored["error_traceback"]
    assert traceback.startswith("Traceback (most recent call last):")
    assert "EngineeringFailure" in traceback.rstrip().splitlines()[-1]
    assert result.error_traceback == traceback

    logs = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)[-1].content
    report = build_failure_report(stored, logs=logs["logs"], max_resumes=10)
    assert report is not None
    assert report["what"]["rule"] == "NO_CHANGES.UNSPECIFIED"
    assert report["what"]["phase"] == "harness"
    assert report["expected"] == "the agent changes at least one file"
    assert report["traceback"] == traceback
    assert report["resume"]["remaining"] == 10
    timeline = {row["phase"]: row["result"] for row in report["timeline"]}
    assert timeline["baseline"] == "completed" and timeline["harness"] == "failed"
    assert timeline["post_run_tests"] == "not reached"
    assert report["next_steps"]


def test_the_stored_traceback_holds_no_secret(env: RunEnv) -> None:
    injector, _ = inject(env, secrets=True)
    injector.always(
        "harness",
        harness_failure(f"OpenCode exited 1: unauthorized for key {FAKE_MODEL_KEY}"),
    )

    run(env)

    stored = run_artefact(env).content
    assert FAKE_MODEL_KEY not in str(stored)
    assert stored["error_traceback"]


class EditsThenTimesOut(CodingHarness):
    """Edits a file and runs out of time on its first attempt; does nothing on the retry."""

    name = "edits-then-times-out"

    def __init__(self) -> None:
        self.calls = 0

    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        self.calls += 1
        if self.calls == 1:
            app = workspace / "app.py"
            app.write_text(app.read_text(encoding="utf-8") + "\nAGENT_EDIT = 1\n", encoding="utf-8")
        return failed_result(
            task,
            harness_name=self.name,
            category=FailureCategory.TIMEOUT,
            reason="OpenCode exceeded the 120s timeout and was killed",
            status=CodingStatus.TIMEOUT,
        )


def test_the_work_of_a_timed_out_attempt_survives_the_retrys_reset(env: RunEnv) -> None:
    """The retry resets the clone before the second attempt. Before the fix, that wiped the
    agent's edits: a failed run kept an empty patch and a file list of what the reset removed."""
    harness = EditsThenTimesOut()
    env.deps.harness = harness
    env.deps.sleep = lambda _seconds: None

    result = run(env)

    assert result.status == "FAILED" and harness.calls == 2  # it was retried once
    stored = run_artefact(env).content
    assert stored["patch_preserved"] is True
    assert "app.py" in stored["changed_files"]
    patch = artefacts_of(env, ArtefactType.CODE_EXECUTION_RESULT)[-1].content["patch"]
    assert "+AGENT_EDIT = 1" in patch
