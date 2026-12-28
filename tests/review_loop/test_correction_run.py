"""``run_engineering`` for iteration 2 and later: the correction continues the same branch.

Real GitLab integration service and git against a local bare remote, scripted harness, no Docker,
no network. The loop as a whole is tested in ``test_loop.py``; this file pins the correction run's
own rules: it needs the previous iteration's pushed commit still at the branch head, records the
iteration count once, and may start from failing tests.
"""

from __future__ import annotations

import copy
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus
from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
)
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener
from gtaf_factory.schemas.fixtures import load_fixture
from tests.engineering.run_support import BRANCH, RunEnv, ScriptedHarness, git, heads, make_run_env
from tests.review_loop.support import attempt_files, fixed_files


def run(env: RunEnv, iteration: int) -> EngineeringRunResult:
    return run_engineering(
        env.workflow_id, iteration, deps=env.deps, options=EngineeringRunOptions()
    )


def state(env: RunEnv) -> WorkflowState:
    env.db.refresh(env.seeded.workflow)
    return env.seeded.workflow.current_state


def send_back(env: RunEnv, *, with_review: bool = True) -> None:
    """What CI or the review does after iteration 1 (the run left the workflow in ``CI_RUNNING``):
    it sends the workflow back, ``CI_RUNNING -> CHANGES_REQUIRED``."""
    machine = WorkflowStateMachine([make_audit_listener(env.db, actor_id="test")])
    machine.transition(env.db, env.seeded.workflow, WorkflowState.CHANGES_REQUIRED)
    if with_review:
        content: dict[str, Any] = copy.deepcopy(load_fixture("review")["valid"])
        runs = [
            a
            for a in ArtefactService(env.db).get_for_workflow(env.workflow_id)
            if a.type is ArtefactType.ENGINEERING_RUN
        ]
        content["source_engineering_run_id"] = str(runs[0].artefact_id)
        ArtefactService(env.db).create(
            env.workflow_id, ArtefactType.REVIEW_REPORT, content, produced_by="reviewer"
        )
    env.db.commit()


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db, harness=ScriptedHarness(fixed_files))


def first_iteration(env: RunEnv) -> EngineeringRunResult:
    result = run(env, 1)
    assert result.succeeded, result.error_message
    return result


# ----- the branch must be exactly where the previous iteration left it ----------------------------


def test_a_correction_commits_on_top_of_the_previous_commit(env: RunEnv) -> None:
    first = first_iteration(env)
    send_back(env)
    env.harness._files = attempt_files(2)

    second = run(env, 2)

    assert second.succeeded and second.iteration == 2
    assert second.branch == first.branch == BRANCH
    assert second.commit_sha != first.commit_sha
    assert heads(env.bare)[BRANCH] == second.commit_sha
    assert git(env.bare, "rev-parse", f"{second.commit_sha}^") == first.commit_sha
    assert state(env) is WorkflowState.CI_RUNNING  # on to CI, never past it


def test_a_branch_that_moved_is_refused_and_nothing_is_pushed(env: RunEnv) -> None:
    first = first_iteration(env)
    send_back(env)
    # someone else pushes to the feature branch between the iterations
    other = env.tmp_path / "other"
    git(env.tmp_path, "clone", "--quiet", str(env.bare), str(other))
    git(other, "checkout", "--quiet", "-B", BRANCH, f"origin/{BRANCH}")
    (other / "extra.py").write_text("x = 1\n", encoding="utf-8")
    git(other, "add", "-A")
    git(other, "-c", "user.name=O", "-c", "user.email=o@example.invalid", "commit", "-qm", "moved")
    git(other, "push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}")
    moved = heads(env.bare)[BRANCH]
    env.harness._files = attempt_files(2)
    calls_before = len(env.harness.calls)

    second = run(env, 2)

    assert not second.succeeded
    assert second.error_category == "GIT_CONFLICT" and second.failed_phase == "preflight"
    assert second.error_rule_id == "engineering.branch_moved"
    assert len(env.harness.calls) == calls_before  # the agent never ran
    assert heads(env.bare)[BRANCH] == moved != first.commit_sha  # and nothing was pushed
    # a refusal before the run started changes no state: the workflow is still waiting for it
    assert state(env) is WorkflowState.CHANGES_REQUIRED


def test_a_branch_that_is_gone_is_refused(env: RunEnv) -> None:
    first_iteration(env)
    send_back(env)
    git(env.bare, "update-ref", "-d", f"refs/heads/{BRANCH}")

    second = run(env, 2)

    assert not second.succeeded and second.error_rule_id == "engineering.branch_missing"
    assert BRANCH not in heads(env.bare)  # it was not silently recreated


def test_a_correction_needs_the_previous_iterations_pushed_run(env: RunEnv) -> None:
    # CHANGES_REQUIRED without any engineering run behind it
    machine = WorkflowStateMachine([make_audit_listener(env.db, actor_id="test")])
    machine.transition(env.db, env.seeded.workflow, WorkflowState.ENGINEERING_RUNNING)
    machine.transition(env.db, env.seeded.workflow, WorkflowState.CI_RUNNING)
    machine.transition(env.db, env.seeded.workflow, WorkflowState.CHANGES_REQUIRED)
    env.db.commit()

    result = run(env, 2)

    assert not result.succeeded and result.error_rule_id == "engineering.no_previous_run"
    assert env.harness.calls == []


def test_iteration_two_cannot_start_from_ready_for_implementation(env: RunEnv) -> None:
    result = run(env, 2)

    assert not result.succeeded and result.error_rule_id == "engineering.wrong_state"
    assert state(env) is WorkflowState.READY_FOR_IMPLEMENTATION  # unchanged


def test_iteration_one_never_adopts_a_branch_that_already_exists(env: RunEnv) -> None:
    first = first_iteration(env)
    # back to the start with the branch still on the remote: a first run must not adopt it
    env.db.execute(
        update(Workflow)
        .where(Workflow.workflow_id == env.workflow_id)
        .values(current_state=WorkflowState.READY_FOR_IMPLEMENTATION)
    )
    env.db.commit()

    again = run(env, 1)

    # The branch is this workflow's own (an earlier run pushed it and was cut short): the run is
    # refused before anything happens, so a person decides what becomes of that branch.
    assert again.status == "FAILED" and again.branch is None
    assert again.error_rule_id == "engineering.branch_exists"
    assert heads(env.bare)[BRANCH] == first.commit_sha  # the existing branch did not move


# ----- tests that fail before the correction ------------------------------------------------------


def test_a_correction_does_not_run_the_baseline_tests_at_all(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A correction starts from code already sent back, so the tests may fail there and the answer
    would change nothing: the minutes are not spent (the first run still needs the baseline)."""
    from gtaf_factory.orchestrator.engineer import run as run_module

    phases: list[str] = []
    real = run_module._run_tests

    def counting(ctx: Any, phase: Any):
        phases.append(phase)
        return real(ctx, phase)

    first_iteration(env)
    send_back(env)
    monkeypatch.setattr(run_module, "_run_tests", counting)
    env.harness._files = attempt_files(2)

    second = run(env, 2)

    assert second.succeeded
    assert phases == ["post_run"]  # the baseline was not run
    assert second.baseline is None


def test_a_first_run_with_failing_baseline_tests_is_still_refused(
    env: RunEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.orchestrator.engineer import run as run_module

    real = run_module._run_tests

    def failing_baseline(ctx: Any, phase: Any):
        summary = real(ctx, phase)
        if phase == "baseline":
            return summary.model_copy(update={"passed": False, "status": "failed", "exit_code": 1})
        return summary

    monkeypatch.setattr(run_module, "_run_tests", failing_baseline)

    result = run(env, 1)

    assert not result.succeeded and "BASELINE_FAILING" in (result.error_message or "")


# ----- iteration_count: set in one place, once per correction -------------------------------------


def test_iteration_count_counts_corrections_not_the_first_attempt(env: RunEnv) -> None:
    first_iteration(env)
    assert env.seeded.workflow.iteration_count == 0

    send_back(env)
    env.harness._files = attempt_files(2)
    run(env, 2)

    env.db.refresh(env.seeded.workflow)
    assert env.seeded.workflow.iteration_count == 1


def test_a_failed_correction_still_counts_and_is_not_counted_twice(env: RunEnv) -> None:
    first_iteration(env)
    send_back(env)
    env.harness._status = CodingStatus.FAILED
    failed = run(env, 2)
    assert not failed.succeeded
    env.db.refresh(env.seeded.workflow)
    assert env.seeded.workflow.iteration_count == 1  # the correction was started

    # the same iteration run again (what a resume does) leaves the count where it is
    env.db.execute(
        update(Workflow)
        .where(Workflow.workflow_id == env.workflow_id)
        .values(current_state=WorkflowState.CHANGES_REQUIRED)
    )
    env.db.commit()
    env.harness._status = CodingStatus.SUCCESS
    env.harness._files = attempt_files(2)
    again = run(env, 2)

    env.db.refresh(env.seeded.workflow)
    assert again.succeeded and env.seeded.workflow.iteration_count == 1


def test_the_run_artefact_of_a_correction_is_linked_to_its_review(env: RunEnv) -> None:
    first_iteration(env)
    send_back(env)
    env.harness._files = attempt_files(2)

    second = run(env, 2)

    artefacts = ArtefactService(env.db)
    review = next(
        a
        for a in artefacts.get_for_workflow(env.workflow_id)
        if a.type is ArtefactType.REVIEW_REPORT
    )
    run_artefact = artefacts.get_latest_version(uuid.UUID(str(second.engineering_run_artefact_id)))
    assert str(review.artefact_id) in (run_artefact.parent_ids or [])
    assert str(env.seeded.story.artefact_id) in (run_artefact.parent_ids or [])
    assert run_artefact.content["iteration"] == 2
