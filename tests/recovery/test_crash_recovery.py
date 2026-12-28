"""The *crash* variant for the delivery stages: an unhandled exception raised inside the stage.

Unlike a hard kill the process lives on, so the code gets to react; what it leaves must still be
resumable. The first orchestrator hits the crash (in this process, against the throw-away
database); a second, fresh one over the same database, remote and disk resumes. Verified with a
fake coding harness, CI sandbox and Reviewer model and a local git remote; real PostgreSQL, real
git.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.engineer.resume import ResumeOverride, resume_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from gtaf_factory.orchestrator.traceability import TraceabilityService
from tests.engineering.run_support import heads
from tests.recovery.support import artefact_hashes, audit_events, executions, state_of
from tests.recovery.test_engineering_recovery import BRANCH, fresh_orchestrator
from tests.review_loop.support import (
    SequencedHarness,
    attempt_files,
    make_loop_env,
    review_passed,
)


class Crash(RuntimeError):
    """The unhandled error injected into a stage."""


def first_orchestrator(tmp_path: Path, db: Session):  # type: ignore[no-untyped-def]
    env = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_passed()],
        harness=SequencedHarness([attempt_files(1), attempt_files(2)]),
    )
    db.commit()  # the seeded workflow is committed before anything runs
    return env


class Resumed:
    """A killed or crashed run's workflow, as a fresh orchestrator finds it."""

    def __init__(self, tmp_path: Path, db: Session, first: Any) -> None:
        class Killed:
            workflow_id = first.workflow_id
            bare = first.run_env.bare

        self.killed = Killed()
        self.env = fresh_orchestrator(tmp_path, db, self.killed)  # type: ignore[arg-type]


# ----- engineering -----


def test_a_crash_in_engineering_is_recorded_and_the_resume_redoes_only_that_attempt(
    rdb: Session, tmp_path: Path
) -> None:
    first = first_orchestrator(tmp_path, rdb)
    wf = first.workflow_id
    first.run_env.harness.run = lambda task, workspace: (_ for _ in ()).throw(Crash("boom"))  # type: ignore[method-assign,assignment]
    before = artefact_hashes(rdb, wf)

    first.run_graph(start="engineering")  # the run records the failure and the loop stops

    assert state_of(rdb, wf) == "FAILED"
    failed_rows = [(r.agent_type, str(r.status)) for r in executions(rdb, wf)]
    assert failed_rows == [("engineer", "FAILED")]  # the attempt is a marked failure, not RUNNING
    runs = first.artefacts(ArtefactType.ENGINEERING_RUN)
    assert [r.content["status"] for r in runs] == ["FAILED"]
    assert list(heads(first.run_env.bare)) == ["main"]  # nothing half-pushed

    env = Resumed(tmp_path, rdb, first).env
    result = resume_engineering(
        wf,
        deps=env.run_env.deps,
        options=EngineeringRunOptions(),
        override=ResumeOverride(by="tester", reason="the crash was a one-off"),
    )

    assert result.status == "SUCCEEDED" and len(env.harness.calls) == 1
    assert len(env.llm.calls) == 0  # only the stage that failed was redone
    after = artefact_hashes(rdb, wf)
    assert {key: after[key] for key in before} == before  # everything valid before is unchanged
    assert len(env.artefacts(ArtefactType.ENGINEERING_TASK)) == 1  # the manifest was reused
    workflow = rdb.get(Workflow, wf)
    assert workflow is not None and workflow.iteration_count == 0
    assert state_of(rdb, wf) == "CI_RUNNING"
    assert set(heads(first.run_env.bare)) == {"main", BRANCH}


# ----- CI -----


def test_a_crash_in_ci_is_recorded_and_fails_the_workflow_visibly_without_touching_the_work(
    rdb: Session, tmp_path: Path
) -> None:
    """The CI step catches an unexpected error itself: the workflow is FAILED with the error on the
    audit trail, never stuck in CI_RUNNING. That is a human-owned state (restoring it is a
    deliberate act), so there is nothing to resume; what matters is that nothing valid was lost."""
    first = first_orchestrator(tmp_path, rdb)
    wf = first.workflow_id

    def crash(spec: Any, context: Any = "validation") -> Any:
        raise Crash("boom in ci")

    first.ci_sandbox.run = crash  # type: ignore[method-assign]
    first.run_graph(start="engineering")  # the CI step records the crash, it does not propagate

    assert state_of(rdb, wf) == "FAILED"
    commit = heads(first.run_env.bare)[BRANCH]
    assert len(first.history(ArtefactType.ENGINEERING_RUN)) == 1  # the code and its record are kept
    assert not first.run_env.harness.calls[1:]  # no second attempt was started
    assert len(first.llm.calls) == 0  # and the Reviewer was never asked
    trail = " ".join(f"{e.event_type} {e.event_metadata}" for e in audit_events(rdb, wf))
    assert "Crash" in trail, "the CI crash must be on the audit trail"
    assert heads(first.run_env.bare)[BRANCH] == commit
    assert TraceabilityService(rdb).validate_workflow(wf) == []


# ----- review -----


def test_a_crash_in_review_leaves_the_stage_to_be_run_again_without_ci_or_engineering(
    rdb: Session, tmp_path: Path
) -> None:
    first = first_orchestrator(tmp_path, rdb)
    wf = first.workflow_id

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise Crash("boom in review")

    first.llm.complete = crash  # type: ignore[method-assign]
    with pytest.raises(Crash):
        first.run_graph(start="engineering")

    assert state_of(rdb, wf) == "REVIEW_RUNNING"
    assert len(first.history(ArtefactType.CI_RESULT)) == 1
    assert first.artefacts(ArtefactType.REVIEW_REPORT) == []
    before = artefact_hashes(rdb, wf)

    env = Resumed(tmp_path, rdb, first).env
    env.run_graph(start="review")

    assert state_of(rdb, wf) == "REVIEW_PASSED"
    assert len(env.harness.calls) == 0 and env.ci_sandbox.commands == []  # CI and code reused
    assert len(env.llm.calls) == 1  # exactly the review call
    after = artefact_hashes(rdb, wf)
    assert {key: after[key] for key in before} == before
    assert len(env.artefacts(ArtefactType.REVIEW_REPORT)) == 1
    workflow = rdb.get(Workflow, wf)
    assert workflow is not None and workflow.iteration_count == 0
    assert TraceabilityService(rdb).validate_workflow(wf) == []
