"""FR-19 categories 9, 10, 11 and the CI / Reviewer sides of 2, 4, 5 and 6.

Matrix rows 9 (build failure), 10 (test failure), 11 (review failure), and the CI timeout, the CI
Docker failure and the Reviewer's schema, rate-limit and key failures. Real: the database, the
state machine, the CI gate and step, the Review step and service, the engineering run and git
(against a local bare remote). Fake: the coding harness, the CI sandbox (scripted outcomes per
command) and the Reviewer model (scripted answers). No Docker, no network, no model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.session import get_db
from gtaf_factory.integrations.llm.exceptions import LLMAuthenticationError, LLMRateLimitError
from gtaf_factory.orchestrator.artefacts.hashing import calculate_content_hash
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci.step import CiStepService, StaticWorkspaceProvider
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.models import SandboxResult, SandboxStatus
from tests.review.support import dumps, findings, met
from tests.review_loop.support import (
    LoopEnv,
    SequencedHarness,
    attempt_files,
    make_loop_env,
    review_changes_required,
    review_changes_required_again,
    review_passed,
)
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result


def plain_pass(check: str = "test") -> str:
    """A passing review whose evidence cites the CI check this run really has."""
    results = [{**met(n), "evidence_refs": ["app.py:3", check]} for n in (1, 2, 3)]
    return dumps(findings("passed", criteria_results=results, summary="AC1-AC3 met; CI passed."))


def three_attempts() -> SequencedHarness:
    return SequencedHarness([attempt_files(n) for n in (1, 2, 3)])


class ScriptedSandbox(FakeSandbox):
    """Per command, the outcomes of its 1st, 2nd, ... run (the last one repeats)."""

    def __init__(self, scripts: dict[str, list[SandboxResult | Exception]]) -> None:
        super().__init__()
        self.scripts = scripts
        self.runs: dict[str, int] = {}

    def run(self, spec: Any, *, context: Any = "validation") -> SandboxResult:
        self.specs.append(spec)
        command = " ".join(spec.command)
        script = self.scripts.get(command) or [sandbox_result()]
        n = self.runs.get(command, 0)
        self.runs[command] = n + 1
        outcome = script[min(n, len(script) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def with_checks(env: LoopEnv, tmp_path: Path, sandbox: FakeSandbox, *checks: str) -> LoopEnv:
    """Run CI with these checks and this scripted sandbox instead of the loop's lint + test."""
    env.ci_sandbox = sandbox
    env.ci = CiStepService(
        env.db,
        runner=sandbox,
        workspaces=StaticWorkspaceProvider(tmp_path / "ci-workspace"),
        config_loader=lambda repository: make_config(*checks),
    )
    return env


FAILED_BUILD = sandbox_result(
    SandboxStatus.FAILED, exit_code=1, stderr="Module not found: Error: Can't resolve './x'"
)
FAILED_TEST = sandbox_result(SandboxStatus.FAILED, exit_code=1, stdout="1 failed, 3 passed")
TIMED_OUT = sandbox_result(SandboxStatus.TIMED_OUT, exit_code=None)


def stored_ci(env: LoopEnv) -> list[Any]:
    return env.history(ArtefactType.CI_RESULT)


def assert_history_intact(env: LoopEnv) -> None:
    """Nothing valid was overwritten: every stored version still matches its hash."""
    for kind in (
        ArtefactType.ENGINEERING_RUN,
        ArtefactType.CI_RESULT,
        ArtefactType.REVIEW_REPORT,
    ):
        for row in env.history(kind):
            assert row.content_hash == calculate_content_hash(row.content), (kind, row.version)


# ----- categories 9 and 10: build and test failures go to the correction loop -----


@pytest.mark.parametrize(
    ("check", "command", "failed", "category"),
    [
        ("build: npm run build", "npm run build", FAILED_BUILD, "BUILD_FAILURE"),
        ("test: npm test", "npm test", FAILED_TEST, "TEST_FAILURE"),
    ],
    ids=["build failure", "test failure"],
)
def test_a_failed_required_check_goes_back_to_engineering_and_the_correction_passes(
    tmp_path: Path, db: Session, check: str, command: str, failed: SandboxResult, category: str
) -> None:
    env = make_loop_env(
        tmp_path, db, review_answers=[plain_pass(check.split(":")[0])], harness=three_attempts()
    )
    with_checks(env, tmp_path, ScriptedSandbox({command: [failed, sandbox_result()]}), check)

    env.run_graph()

    assert env.workflow.current_state is WorkflowState.REVIEW_PASSED
    transitions = env.transitions()
    assert ("CI_RUNNING", "CHANGES_REQUIRED") in transitions  # routed back, not failed
    assert ("CHANGES_REQUIRED", "ENGINEERING_RUNNING") in transitions
    assert env.workflow.iteration_count == 1
    first, second = stored_ci(env)
    assert first.content["status"] == "failed" and second.content["status"] == "passed"
    (outcome,) = first.content["checks"]
    assert outcome["failure_category"] == category
    assert outcome["failure_reason"]
    assert len(env.llm.calls) == 1  # the Reviewer never saw the failed iteration (CI gate first)
    assert len(env.harness.calls) == 2
    runs = env.artefacts(ArtefactType.ENGINEERING_RUN)
    assert sorted(r.content["iteration"] for r in runs) == [1, 2]  # the first run is still there
    assert_history_intact(env)


@pytest.mark.parametrize(
    ("check", "command", "failed", "category"),
    [
        ("build: npm run build", "npm run build", FAILED_BUILD, "BUILD_FAILURE"),
        ("test: npm test", "npm test", FAILED_TEST, "TEST_FAILURE"),
    ],
    ids=["build failure", "test failure"],
)
def test_a_check_that_never_passes_is_bounded_then_escalated_with_every_iteration_kept(
    tmp_path: Path, db: Session, check: str, command: str, failed: SandboxResult, category: str
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[plain_pass()], harness=three_attempts())
    with_checks(env, tmp_path, ScriptedSandbox({command: [failed]}), check)

    env.run_graph(recursion_limit=60)

    assert env.workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    assert len(env.harness.calls) == 3  # policy review_loop.max_engineering_iterations
    assert len(env.llm.calls) == 0  # a deterministic failure is never reviewed away
    ci = stored_ci(env)
    assert [c.content["iteration"] for c in ci] == [1, 2, 3]
    assert {c.content["checks"][0]["failure_category"] for c in ci} == {category}
    assert [r.content["iteration"] for r in env.history(ArtefactType.ENGINEERING_RUN)] == [1, 2, 3]
    reports = env.artefacts(ArtefactType.ESCALATION_REPORT)
    assert len(reports) == 1 and reports[0].content["reason"] == "iteration_limit_reached"
    assert_history_intact(env)


# ----- category 5 (CI) and 6 (Docker, CI side) -----


def test_a_required_check_that_times_out_is_correctable_and_recorded_as_a_timeout(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    with_checks(
        env,
        tmp_path,
        ScriptedSandbox({"npm test": [TIMED_OUT, sandbox_result()]}),
        "test: npm test",
    )

    env.run_graph()

    first, second = stored_ci(env)
    assert first.content["checks"][0]["status"] == "timed_out"
    assert first.content["checks"][0]["failure_category"] == "TIMEOUT"
    assert ("CI_RUNNING", "CHANGES_REQUIRED") in env.transitions()  # policy: correctable
    assert second.content["status"] == "passed"
    assert env.workflow.current_state is WorkflowState.REVIEW_PASSED


def test_docker_unavailable_during_ci_is_an_error_not_a_verdict_on_the_code(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    unavailable = SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "Docker is not running")
    with_checks(env, tmp_path, ScriptedSandbox({"npm test": [unavailable]}), "test: npm test")

    env.run_graph()

    # the sandbox could not run the check: the code was not judged, so the engineer is not asked
    # to "fix" it, and the Reviewer is never reached
    (ci,) = stored_ci(env)
    assert ci.content["status"] == "error"
    assert ci.content["checks"][0]["failure_category"] == "DOCKER_FAILURE"
    assert env.workflow.current_state is WorkflowState.FAILED
    assert len(env.harness.calls) == 1 and len(env.llm.calls) == 0
    runs = env.artefacts(ArtefactType.ENGINEERING_RUN)
    assert len(runs) == 1 and runs[0].content["status"] == "SUCCEEDED"  # the work is preserved
    assert ("CI_RUNNING", "FAILED") in env.transitions()
    assert_history_intact(env)


# ----- category 11: review failure -> escalation -----


def test_a_reviewer_that_keeps_asking_for_changes_escalates_and_keeps_every_review(
    tmp_path: Path, db: Session
) -> None:
    answers = [review_changes_required(), *[review_changes_required_again(n) for n in (2, 3, 4)]]
    env = make_loop_env(tmp_path, db, review_answers=answers, harness=three_attempts())

    env.run_graph(recursion_limit=60)

    assert env.workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    assert len(env.harness.calls) == 3  # never a fourth run
    reviews = env.history(ArtefactType.REVIEW_REPORT)
    assert [(r.version, r.content["iteration"]) for r in reviews] == [(1, 1), (2, 2), (3, 3)]
    assert {r.content["decision"] for r in reviews} == {"changes_required"}
    assert [r.content["iteration"] for r in env.history(ArtefactType.ENGINEERING_RUN)] == [1, 2, 3]
    assert_history_intact(env)
    # the escalation is audited and told apart from a crash
    (report,) = env.artefacts(ArtefactType.ESCALATION_REPORT)
    assert report.content["reason"] == "iteration_limit_reached"

    # ... and the API shows it
    def same_session() -> Any:
        yield db

    app.dependency_overrides[get_db] = same_session
    try:
        body = TestClient(app).get(f"/workflows/{env.workflow_id}").json()
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert body["current_state"] == "HUMAN_INTERVENTION_REQUIRED"
    assert body["escalation"]["reason"] == "iteration_limit_reached"
    # (the API reads the shipped limit, the loop here ran with its own limit of three)
    assert body["iteration_limit"]["iteration_count"] == 3


# ----- the Reviewer's own failures -----


def review_failures(env: LoopEnv) -> list[Any]:
    """The audit events the Reviewer wrote when a review failed (whatever their event type)."""
    return [
        e
        for e in AuditService(env.db).list_for_workflow(env.workflow_id)
        if (e.event_metadata or {}).get("event") == "review_failed"
    ]


def test_invalid_review_output_is_corrected_then_fails_with_no_review_stored(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=["not json at all"] * 8)
    attempts = env.run_env.deps.policy.schema_correction_attempts() + 1

    env.run_graph()

    assert len(env.llm.calls) == attempts  # first answer + the policy's corrections
    assert env.artefacts(ArtefactType.REVIEW_REPORT) == []  # nothing stored as a review
    assert env.workflow.current_state is WorkflowState.FAILED
    (failure,) = review_failures(env)
    assert failure.event_metadata["category"] == "INVALID_OUTPUT"
    assert failure.event_metadata["attempts"] == attempts
    runs = env.artefacts(ArtefactType.ENGINEERING_RUN)
    assert len(runs) == 1 and len(env.artefacts(ArtefactType.CI_RESULT)) == 1  # preserved
    assert_history_intact(env)


def test_a_review_that_cites_a_criterion_the_story_does_not_have_is_rejected(
    tmp_path: Path, db: Session
) -> None:
    unknown = findings("passed", criteria_results=[met(1), met(2), met(3), met(9)])
    env = make_loop_env(tmp_path, db, review_answers=[dumps(unknown)] * 6)

    env.run_graph()

    assert env.artefacts(ArtefactType.REVIEW_REPORT) == []  # the dangling reference is not stored
    assert env.workflow.current_state is WorkflowState.FAILED
    assert [e.event_metadata["category"] for e in review_failures(env)] == ["GUARDRAIL_VIOLATION"]


def test_a_reviewer_rate_limit_waits_for_retry_after_and_recovers(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(
        tmp_path, db, review_answers=[LLMRateLimitError("429", retry_after=5.0), review_passed()]
    )

    env.run_graph()

    assert env.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert env.sleeps == [5.0]
    (retry,) = [
        e for e in env.events(AuditEventType.RETRY) if e.event_metadata["event"] == "review_retry"
    ]
    assert retry.event_metadata["category"] == "RATE_LIMITED"
    assert retry.event_metadata["delay_seconds"] == 5.0


def test_a_reviewer_rate_limit_that_never_clears_stops_resumable_after_the_bound(
    tmp_path: Path, db: Session
) -> None:
    env = make_loop_env(tmp_path, db, review_answers=[LLMRateLimitError("429")] * 10)

    env.run_graph()

    assert len(env.llm.calls) == 5  # policy RATE_LIMITED: 5 attempts, then it stops
    assert len(env.sleeps) == 4
    assert env.workflow.current_state is WorkflowState.REVIEW_RUNNING  # stalled, not failed
    assert env.artefacts(ArtefactType.REVIEW_REPORT) == []
    assert len(env.artefacts(ArtefactType.CI_RESULT)) == 1


def test_a_rejected_reviewer_key_is_not_retried(tmp_path: Path, db: Session) -> None:
    env = make_loop_env(
        tmp_path, db, review_answers=[LLMAuthenticationError("401"), review_passed()]
    )

    env.run_graph()

    assert len(env.llm.calls) == 1 and env.sleeps == []  # asking again cannot help
    assert env.workflow.current_state is WorkflowState.FAILED  # a human has to fix the key
    assert [e.event_metadata["category"] for e in review_failures(env)] == ["LLM_API_ERROR"]
    assert len(env.artefacts(ArtefactType.CI_RESULT)) == 1  # the earlier stages are preserved
    assert env.artefacts(ArtefactType.REVIEW_REPORT) == []
