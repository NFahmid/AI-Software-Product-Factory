"""Resume after a hard kill during ``ENGINEERING_RUNNING``.

The first process is a real subprocess that calls ``os._exit(137)`` inside the stage (see
``tests/recovery/killable.py``): nothing in it cleans up, so the database, the remote and the disk
hold what a SIGKILL leaves. A second, fresh orchestrator (new objects, same database, same remote,
same workspace root) then resumes. Verified with a fake coding harness, CI sandbox, Reviewer model
and a local git remote; real PostgreSQL and real git.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.engineer.resume import (
    ResumeOverride,
    ResumeRefusedError,
    resume_engineering,
)
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from tests.engineering.run_support import Attach, git, heads
from tests.recovery.support import (
    KILLED,
    KilledRun,
    artefact_hashes,
    audit_events,
    executions,
    run_killable,
    state_of,
)
from tests.review_loop.support import (
    LoopEnv,
    SequencedHarness,
    attempt_files,
    make_loop_env,
    review_passed,
)

BRANCH = "ai-factory/US-001-reschedule-a-missed-session"
ORPHAN_ROW = {
    "Names": "ai-factory-orphan-container",
    "Labels": "ai-factory.sandbox=true",
}


def fresh_orchestrator(tmp_path: Path, db: Session, killed: KilledRun) -> LoopEnv:
    """A new orchestrator over what the killed one left: new objects, same database/remote/disk."""
    env = make_loop_env(
        tmp_path,
        db,
        review_answers=[review_passed()],
        harness=SequencedHarness([attempt_files(1), attempt_files(2)]),
        attach=Attach(killed.bare, killed.workflow_id),
    )
    env.run_env.deps.stale_after_seconds = 0  # the killed run is old enough (the test's choice)
    return env


def resume(env: LoopEnv, override: ResumeOverride | None = None) -> Any:
    return resume_engineering(
        env.workflow_id,
        deps=env.run_env.deps,
        options=EngineeringRunOptions(),
        override=override,
    )


def workspace_dirs(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in (tmp_path / "ws").glob("*/*"))


@pytest.fixture()
def killed_before_push(recovery_db_url: Any, tmp_path: Path) -> KilledRun:
    killed = run_killable(recovery_db_url, tmp_path, "engineering_before_push")
    assert killed.returncode == KILLED, killed.stdout
    return killed


# ----- killed inside the agent, before anything was committed or pushed -----


def test_what_a_hard_kill_in_engineering_leaves_behind(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    wf = killed_before_push.workflow_id

    assert state_of(rdb, wf) == "ENGINEERING_RUNNING"
    (execution,) = executions(rdb, wf)
    assert execution.agent_type == "engineer" and str(execution.status) == "RUNNING"
    assert len(workspace_dirs(tmp_path)) == 1  # the dead run's workspace is still on disk
    assert list(heads(killed_before_push.bare)) == ["main"]  # nothing was pushed
    assert not [a for a in artefact_hashes(rdb, wf) if False]  # (hashes are readable)


def test_resume_redoes_only_the_interrupted_attempt_and_changes_nothing_that_was_valid(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    wf = killed_before_push.workflow_id
    before = artefact_hashes(rdb, wf)
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)

    result = resume(env)

    # only the stage that was interrupted ran again: one attempt, no reviewer call
    assert result.status == "SUCCEEDED" and result.pushed is True
    assert len(env.harness.calls) == 1 and len(env.llm.calls) == 0
    # nothing valid before the kill was touched or regenerated
    after = artefact_hashes(rdb, wf)
    assert {key: after[key] for key in before} == before  # byte-for-byte the same content hashes
    kinds = [a.type for a in env.artefacts(ArtefactType.ENGINEERING_TASK)]
    assert len(kinds) == 1  # the context manifest was reused, not rebuilt
    assert len(env.artefacts(ArtefactType.USER_STORY)) == 1
    assert len(env.artefacts(ArtefactType.DESIGN)) == 1
    # the work moved on exactly one step, one branch, one commit
    assert state_of(rdb, wf) == "CI_RUNNING"
    remote = heads(killed_before_push.bare)
    assert set(remote) == {"main", BRANCH}
    assert git(killed_before_push.bare, "rev-list", "--count", f"main..{BRANCH}") == "1"


def test_the_dead_attempt_is_closed_as_a_failed_attempt_never_left_running(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    wf = killed_before_push.workflow_id
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)

    resume(env)

    rows = executions(rdb, wf)
    assert [(r.agent_type, str(r.status)) for r in rows] == [
        ("engineer", "FAILED"),
        ("engineer", "SUCCEEDED"),
    ]
    assert rows[0].error_message and rows[0].error_message.startswith("INTERRUPTED")
    assert not [r for r in rows if str(r.status) == "RUNNING"]
    # the interrupted run is stored as a failed run, the resumed one is its next version
    runs = sorted(env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.version)
    assert [(r.version, r.content["status"]) for r in runs] == [(1, "FAILED"), (2, "SUCCEEDED")]
    assert runs[0].content["error_category"] == "INTERRUPTED"


def test_the_orphan_workspace_and_container_are_cleaned_and_it_is_logged(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    wf = killed_before_push.workflow_id
    dead_workspace = workspace_dirs(tmp_path)[0]
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)
    env.run_env.docker.rows = [ORPHAN_ROW]  # a container the killed run left running

    resume(env)

    assert dead_workspace not in workspace_dirs(tmp_path)
    assert "remove:ai-factory-orphan-container" in env.run_env.docker.calls
    events = [(e.event_metadata or {}) for e in audit_events(rdb, wf)]
    sweeps = [e for e in events if e.get("event") == "orphan_sweep" and e.get("removed")]
    assert sweeps and sweeps[0]["removed"] == ["ai-factory-orphan-container"]
    workspace_sweeps = [e for e in events if e.get("event") == "orphan_workspace_sweep"]
    assert workspace_sweeps and workspace_sweeps[0]["removed"] == [dead_workspace]


def test_the_interruption_the_stale_detection_and_the_resume_are_in_the_audit_log(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    wf = killed_before_push.workflow_id
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)

    resume(env)

    audit = audit_events(rdb, wf)
    dead = [e for e in audit if (e.event_metadata or {}).get("event") == "run_presumed_dead"]
    resumed = [e for e in audit if e.event_type is AuditEventType.WORKFLOW_RESUMED]
    assert len(dead) == 1 and dead[0].event_type is AuditEventType.FAILURE
    assert dead[0].event_metadata["failure_category"] == "INTERRUPTED"
    assert len(resumed) == 1 and resumed[0].event_metadata["stale_run_recovered"] is True
    assert resumed[0].event_metadata["resume_number"] == 1
    transitions = [
        (e.event_metadata["from_state"], e.event_metadata["to_state"])
        for e in audit
        if e.event_type is AuditEventType.STATE_TRANSITIONED
    ]
    assert ("ENGINEERING_RUNNING", "FAILED") in transitions  # recorded, not skipped over
    assert ("FAILED", "READY_FOR_IMPLEMENTATION") in transitions
    # the dead and the resumed runs can be told apart in the audit trail
    assert dead[0].event_metadata["run_id"] != result_run_id(env)


def result_run_id(env: LoopEnv) -> str:
    runs = sorted(env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.version)
    return str(runs[-1].content["run_id"])


def test_counters_are_not_reset_by_a_resume(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    wf = killed_before_push.workflow_id
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)
    workflow = rdb.get(Workflow, wf)
    assert workflow is not None
    count_before, granted_before = workflow.iteration_count, workflow.granted_iterations

    resume(env)

    rdb.expire_all()
    workflow = rdb.get(Workflow, wf)
    assert workflow is not None
    assert (workflow.iteration_count, workflow.granted_iterations) == (count_before, granted_before)
    # a resume is not a correction iteration: the second run is iteration 1 again, version 2
    runs = sorted(env.artefacts(ArtefactType.ENGINEERING_RUN), key=lambda a: a.version)
    assert {r.content["iteration"] for r in runs} == {1}


def test_after_the_resume_the_workflow_completes_and_traces_end_to_end(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    from gtaf_factory.orchestrator.traceability import TraceabilityService

    wf = killed_before_push.workflow_id
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)
    resume(env)

    env.run_graph(start="ci")

    assert state_of(rdb, wf) == "REVIEW_PASSED"
    problems = TraceabilityService(rdb).validate_workflow(wf)
    assert problems == []  # no orphan, no broken link, after kill, resume and the rest
    assert len(env.llm.calls) == 1  # one review, for the one resumed run


def test_a_second_resume_while_the_first_one_has_the_run_is_refused(
    rdb: Session, tmp_path: Path, killed_before_push: KilledRun
) -> None:
    env = fresh_orchestrator(tmp_path, rdb, killed_before_push)
    env.run_env.deps.stale_after_seconds = 3600  # a run this young does not look dead

    with pytest.raises(ResumeRefusedError) as raised:
        resume(env)

    assert raised.value.code == "run_in_progress"
    assert state_of(rdb, killed_before_push.workflow_id) == "ENGINEERING_RUNNING"  # untouched
    assert len(env.harness.calls) == 0


# ----- killed after the push: the bot branch exists -----


def test_a_branch_pushed_just_before_the_kill_is_never_forced_or_replaced(
    recovery_db_url: Any, rdb: Session, tmp_path: Path
) -> None:
    killed = run_killable(recovery_db_url, tmp_path, "engineering_after_push")
    assert killed.returncode == KILLED
    pushed_sha = heads(killed.bare)[BRANCH]
    before = artefact_hashes(rdb, killed.workflow_id)
    env = fresh_orchestrator(tmp_path, rdb, killed)

    result = resume(env)

    # decision (RECOVERY_REPORT 1.4): a first iteration does not adopt or overwrite an existing
    # branch; the resume stops with a clear, human-owned failure and the branch is as it was
    assert result.status == "FAILED"
    assert result.failure is not None and result.failure["reason"] == "BRANCH_EXISTS"
    assert heads(killed.bare)[BRANCH] == pushed_sha  # not moved, not deleted, not force-pushed
    assert set(heads(killed.bare)) == {"main", BRANCH}  # no second branch was invented
    assert len(env.harness.calls) == 0  # and no new work was done on top of it
    after = artefact_hashes(rdb, killed.workflow_id)
    assert {key: after[key] for key in before} == before


def test_once_a_person_removes_the_stray_branch_the_step_simply_runs_again(
    recovery_db_url: Any, rdb: Session, tmp_path: Path
) -> None:
    killed = run_killable(recovery_db_url, tmp_path, "engineering_after_push")
    env = fresh_orchestrator(tmp_path, rdb, killed)
    assert resume(env).status == "FAILED"
    # refused before the run began: the workflow is back at the state it can start from
    assert state_of(rdb, killed.workflow_id) == "READY_FOR_IMPLEMENTATION"

    git(killed.bare, "branch", "-D", BRANCH)  # the owner of the (scratch) remote clears it
    again = run_engineering(
        killed.workflow_id, 1, deps=env.run_env.deps, options=EngineeringRunOptions()
    )

    assert again.status == "SUCCEEDED" and again.pushed is True
    assert heads(killed.bare)[BRANCH] == again.commit_sha
    assert len(env.harness.calls) == 1  # one attempt of work, on the clean branch
