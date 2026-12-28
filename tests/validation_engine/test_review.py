"""get_ci_result_for_review: what the Reviewer gets, instead of raw logs."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.sandbox.errors import docker_failure, policy_violation
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.validation_engine.recording import run_and_record_validation
from gtaf_factory.validation_engine.review import (
    TAIL_MAX_CHARS,
    TAIL_MAX_LINES,
    CiResultNotFoundError,
    get_ci_result_for_review,
)
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result

FOUR_CHECKS = ("install: npm ci", "lint: npm run lint", "test: npm test", "build: npm run build")


def failed(stdout: str = "", stderr: str = "") -> Any:
    return sandbox_result(SandboxStatus.FAILED, 1, stdout=stdout, stderr=stderr)


def record(
    db: Session,
    workflow: Workflow,
    parent: Artefact,
    iteration: int,
    outcomes: dict | None = None,
    checks: tuple[str, ...] = FOUR_CHECKS,
):
    return run_and_record_validation(
        db,
        workflow.workflow_id,
        Path("."),
        make_config(*checks),
        iteration,
        parent.artefact_id,
        FakeSandbox(outcomes or {}),
    )


def test_the_latest_result_is_returned_by_default(db, workflow, engineering_run):
    record(db, workflow, engineering_run, 1, {"npm test": failed(stderr="old failure")})
    second = record(db, workflow, engineering_run, 2)

    review = get_ci_result_for_review(db, workflow.workflow_id)

    assert review.iteration == 2 and review.passed
    assert review.artefact_id == second.ci_result.artefact_id
    assert review.artefact_version == 2
    assert review.run_id == second.run_id


def test_a_specific_iteration_can_be_requested(db, workflow, engineering_run):
    first = record(db, workflow, engineering_run, 1, {"npm test": failed(stderr="old failure")})
    record(db, workflow, engineering_run, 2)

    review = get_ci_result_for_review(db, workflow.workflow_id, iteration=1)

    assert review.iteration == 1 and not review.passed
    assert review.artefact_version == 1
    assert review.artefact_id == first.ci_result.artefact_id  # same lineage, other version
    assert "old failure" in review.text


def test_a_rerun_of_the_same_iteration_returns_the_newest(db, workflow, engineering_run):
    record(db, workflow, engineering_run, 1, {"npm test": failed(stderr="flaky")})
    again = record(db, workflow, engineering_run, 1)

    review = get_ci_result_for_review(db, workflow.workflow_id, iteration=1)
    assert review.artefact_version == 2 and review.run_id == again.run_id and review.passed


def test_nothing_recorded_is_an_error_not_an_empty_result(db, workflow, engineering_run):
    with pytest.raises(CiResultNotFoundError):
        get_ci_result_for_review(db, workflow.workflow_id)

    record(db, workflow, engineering_run, 1)
    with pytest.raises(CiResultNotFoundError, match="iteration 7"):
        get_ci_result_for_review(db, workflow.workflow_id, iteration=7)
    with pytest.raises(CiResultNotFoundError):
        get_ci_result_for_review(db, uuid.uuid4())


def test_other_workflows_results_are_never_returned(db, workflow, engineering_run):
    record(db, workflow, engineering_run, 1)
    other = Workflow(name="other", created_by="tests@example.com")
    db.add(other)
    db.flush()
    with pytest.raises(CiResultNotFoundError):
        get_ci_result_for_review(db, other.workflow_id)


def test_a_passing_summary(db, workflow, engineering_run):
    record(db, workflow, engineering_run, 1)
    review = get_ci_result_for_review(db, workflow.workflow_id)

    summary = review.summary
    assert summary.status.value == "passed" and summary.judged
    assert summary.headline == "CI PASSED: all 4 required checks passed"
    assert summary.failed_required == [] and summary.failed_optional == [] and summary.skipped == []
    assert (summary.total_checks, summary.passed_checks) == (4, 4)
    assert str(review.artefact_id) in review.text


def test_the_summary_names_each_failed_required_check_with_reason_and_tail(
    db, workflow, engineering_run
):
    outcomes = {
        "npm run lint": failed(stdout="src/a.js 3:1 error no-unused-vars"),
        "npm test": failed(stdout="1 passing", stderr="FAIL src/a.test.js\n  expected 2 got 3"),
    }
    record(db, workflow, engineering_run, 1, outcomes)
    review = get_ci_result_for_review(db, workflow.workflow_id)

    summary = review.summary
    assert summary.headline == "CI FAILED: 2 of 4 required checks did not pass (lint, test)"
    lint, test = summary.failed_required
    assert (lint.name, lint.failure_category.value) == ("lint", "LINT_FAILURE")
    assert lint.failure_reason == "'lint' failed with exit code 1"
    assert "no-unused-vars" in lint.stdout_tail and lint.stderr_tail == ""
    assert (test.name, test.exit_code, test.failure_category.value) == ("test", 1, "TEST_FAILURE")
    assert "expected 2 got 3" in test.stderr_tail and "1 passing" in test.stdout_tail
    assert review.passed is False

    for needle in ("test [test] failed", "TEST_FAILURE", "exit code 1", "expected 2 got 3"):
        assert needle in review.text


def test_only_the_tail_of_a_long_log_reaches_the_reviewer(db, workflow, engineering_run):
    lines = [f"line {i}" for i in range(500)] + ["the actual error"]
    record(
        db,
        workflow,
        engineering_run,
        1,
        {"npm test": failed(stderr="\n".join(lines))},
        checks=("test: npm test",),
    )
    review = get_ci_result_for_review(db, workflow.workflow_id)

    tail = review.summary.failed_required[0].stderr_tail
    assert tail.startswith("[...]") and tail.endswith("the actual error")
    assert len(tail.splitlines()) <= TAIL_MAX_LINES + 1
    assert "line 0" not in tail and "line 100\n" not in tail
    assert len(review.text) < 4 * TAIL_MAX_CHARS


def test_a_single_huge_line_is_cut_to_the_character_budget(db, workflow, engineering_run):
    record(
        db,
        workflow,
        engineering_run,
        1,
        {"npm test": failed(stderr="y" * 100_000 + "\nlast line")},
        checks=("test: npm test",),
    )
    check = get_ci_result_for_review(db, workflow.workflow_id).summary.failed_required[0]
    assert len(check.stderr_tail) <= TAIL_MAX_CHARS + 10 and check.stderr_tail.endswith("last line")
    assert check.output_truncated is True  # the stored excerpt itself was capped


def test_failed_optional_checks_are_listed_without_output_and_do_not_fail_the_run(
    db, workflow, engineering_run
):
    record(
        db,
        workflow,
        engineering_run,
        1,
        {"npm run lint": failed(stderr="style nit")},
        checks=("lint: npm run lint | , required: false", "test: npm test"),
    )
    review = get_ci_result_for_review(db, workflow.workflow_id)

    assert review.passed and review.summary.failed_required == []
    (optional,) = review.summary.failed_optional
    assert optional.name == "lint" and optional.stderr_tail == "" and optional.stdout_tail == ""
    assert "Optional checks that failed" in review.text


def test_skipped_and_rejected_checks_are_explained(db, workflow, engineering_run):
    refusal = policy_violation("executable 'curl' is denied", rule_id="command.denied_executable")
    record(
        db,
        workflow,
        engineering_run,
        1,
        {"curl http://x": refusal},
        checks=("fetch: curl http://x | , stop_on_failure: true", "test: npm test"),
    )
    review = get_ci_result_for_review(db, workflow.workflow_id)

    (fetch,) = review.summary.failed_required
    assert fetch.status.value == "rejected" and fetch.failure_category.value == "POLICY_VIOLATION"
    assert "command.denied_executable" in (fetch.failure_reason or "")
    assert review.summary.skipped == ["test"]
    assert "not run: test" in review.summary.headline
    assert "Skipped: test" in review.text


def test_a_timeout_is_reported_with_its_reason(db, workflow, engineering_run):
    timed_out = sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137, stdout="still going...")
    record(
        db,
        workflow,
        engineering_run,
        1,
        {"npm run build": timed_out},
        checks=("build: npm run build | , timeout_seconds: 30",),
    )
    check = get_ci_result_for_review(db, workflow.workflow_id).summary.failed_required[0]
    assert check.status.value == "timed_out" and check.failure_category.value == "TIMEOUT"
    assert check.failure_reason == "'build' did not finish within 30s and was killed"
    assert "still going..." in check.stdout_tail


def test_a_run_that_could_not_execute_says_the_code_was_not_judged(db, workflow, engineering_run):
    record(
        db,
        workflow,
        engineering_run,
        1,
        {"npm ci": docker_failure("daemon is not running")},
        checks=("install: npm ci", "test: npm test"),
    )
    review = get_ci_result_for_review(db, workflow.workflow_id)

    assert review.status.value == "error" and review.summary.judged is False
    assert "not judged" in review.summary.headline
    assert review.summary.failed_required[0].failure_category.value == "DOCKER_FAILURE"


def test_the_view_carries_what_the_reviewer_needs_to_cite_and_trace(db, workflow, engineering_run):
    recorded = record(db, workflow, engineering_run, 4)
    review = get_ci_result_for_review(db, workflow.workflow_id)

    assert review.artefact_id == recorded.ci_result.artefact_id
    assert review.workflow_id == workflow.workflow_id
    assert review.source_engineering_run_id == engineering_run.artefact_id
    assert review.source_engineering_run_version == 1
    assert review.full_logs_artefact_id == recorded.logs.artefact_id
    dumped = review.model_dump(mode="json")
    assert dumped["summary"]["status"] == "passed" and dumped["artefact_id"]


def test_a_failed_optional_check_says_whether_the_base_branch_already_failed_it(
    db, workflow, engineering_run
):
    """The Reviewer reads why an optional failure is not the change's fault (or that it is)."""

    def baseline(run):
        marks = {"build": True, "lint": False}
        return run.model_copy(
            update={
                "checks": [
                    c.model_copy(update={"fails_on_base": marks[c.name], "base_commit": "f" * 40})
                    if c.name in marks
                    else c
                    for c in run.checks
                ]
            }
        )

    checks = ("install: npm ci", "lint: npm run lint|, required: false", "test: npm test",
              "build: npm run build|, required: false")  # fmt: skip
    run_and_record_validation(
        db,
        workflow.workflow_id,
        Path("."),
        make_config(*checks),
        1,
        engineering_run.artefact_id,
        FakeSandbox({"npm run build": failed(), "npm run lint": failed()}),
        baseline=baseline,
    )

    text = get_ci_result_for_review(db, workflow.workflow_id).text

    assert "build: " in text and "already failing on the base branch (ffffffff)" in text
    assert "do not change code to work around it" in text
    assert "passes on the base branch (ffffffff): this change made it fail" in text
