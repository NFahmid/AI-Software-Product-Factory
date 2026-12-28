"""The review step: routing on the decision, the failure routing table, idempotency and resume.

The Reviewer model is a fake, the diff source is ``FakeDiffSource`` (the real adapter's contract),
everything else (database, artefact store, CI gate, state machine, checkpoints) is real.
"""

from __future__ import annotations

from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.integrations.llm.exceptions import (
    LLMProviderError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.graph.build import build_delivery_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.review import (
    DiffFailureReason,
    DiffUnavailableError,
    ReviewFailureCategory,
    ReviewOutcome,
    ReviewStepError,
    ReviewStepService,
)
from gtaf_factory.orchestrator.review.step import StepOutcome
from gtaf_factory.orchestrator.transient import DEFAULT_STAGE_RETRY
from gtaf_factory.sandbox.models import SandboxStatus
from tests.fakes.diff_source import FakeDiffSource
from tests.fakes.llm_provider import FakeLLMProvider
from tests.review.support import (
    ReviewWorld,
    changes_required_findings,
    dumps,
    findings,
    issue,
    not_met,
    sandbox_result,
)

FAILING_TEST = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="1 failed")


def make_step(
    world: ReviewWorld, responses: list, *, diff_source=None, **settings
) -> tuple[ReviewStepService, FakeLLMProvider, list[float]]:
    service, fake, _ = world.service(
        responses, diff_source=diff_source or FakeDiffSource(), **settings
    )
    sleeps: list[float] = []
    return ReviewStepService(world.db, service, sleep=sleeps.append), fake, sleeps


def events(
    db: Session, world: ReviewWorld, kind: AuditEventType, name: str | None = None
) -> list[Any]:
    found = [
        e for e in AuditService(db).list_for_workflow(world.workflow_id) if e.event_type is kind
    ]
    if name:
        found = [e for e in found if (e.event_metadata or {}).get("event") == name]
    return found


def routed(db: Session, world: ReviewWorld) -> list[Any]:
    return events(db, world, AuditEventType.REVIEW_DECISION, "review_routed")


def reviews(db: Session, world: ReviewWorld):
    found = ArtefactService(db).get_for_workflow(world.workflow_id)
    return [a for a in found if a.type is ArtefactType.REVIEW_REPORT]


def valid_checkpoints(db: Session, world: ReviewWorld):
    return [
        c
        for c in CheckpointService(db).list_for_workflow(world.workflow_id)
        if c.status is CheckpointStatus.VALID
    ]


# ----- routing on the Reviewer's decision ------------------------------------------------------


def test_passed_routes_to_review_passed(db: Session) -> None:
    world = ReviewWorld(db)
    step, fake, _ = make_step(world, [dumps(findings("passed"))])

    result = step.run(world.workflow_id)

    assert result.outcome is ReviewOutcome.PASSED and result.decision == "passed"
    assert (result.from_state, result.to_state) == (
        WorkflowState.REVIEW_RUNNING,
        WorkflowState.REVIEW_PASSED,
    )
    assert result.step_outcome is StepOutcome.ROUTED and not result.reused
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_PASSED
    (route,) = routed(db, world)
    meta = route.event_metadata
    assert meta["outcome"] == "passed" and meta["to_state"] == "REVIEW_PASSED"
    assert meta["review_artefact_id"] == result.review_artefact_id and meta["iteration"] == 1
    latest = CheckpointService(db).get_latest_valid(world.workflow_id)
    assert latest.state is WorkflowState.REVIEW_PASSED
    assert (latest.orchestrator_context or {})["review_decision"] == "passed"
    assert len(fake.calls) == 1


def test_changes_required_routes_to_changes_required(db: Session) -> None:
    world = ReviewWorld(db)
    step, _fake, _ = make_step(world, [dumps(changes_required_findings())])

    result = step.run(world.workflow_id)

    assert result.outcome is ReviewOutcome.CHANGES_REQUIRED
    assert result.to_state is WorkflowState.CHANGES_REQUIRED
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.CHANGES_REQUIRED
    assert CheckpointService(db).get_latest_valid(world.workflow_id).state is (
        WorkflowState.CHANGES_REQUIRED
    )
    assert routed(db, world)[0].event_metadata["decision"] == "changes_required"


def test_the_reviewers_failed_decision_escalates_to_a_human_with_a_report(db: Session) -> None:
    world = ReviewWorld(db)
    answer = findings(
        "failed",
        criteria_results=[not_met(1), not_met(2), not_met(3)],
        blocking_issues=[issue("B1", description="The change is unrelated to the story.")],
    )
    step, _fake, _ = make_step(world, [dumps(answer)])

    result = step.run(world.workflow_id)

    assert result.outcome is ReviewOutcome.ESCALATED and result.decision == "failed"
    assert result.to_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED
    (route,) = routed(db, world)
    assert route.event_metadata["outcome"] == "escalated"
    last = CheckpointService(db).list_for_workflow(world.workflow_id)[-1]
    assert last.status is CheckpointStatus.VALID  # not a failure: a human decides next
    assert (last.orchestrator_context or {})["awaiting_human"] is True
    # the stored review stays: the decision is recorded even though the workflow stopped
    assert [r.content["decision"] for r in reviews(db, world)] == ["failed"]


# ----- the failure routing table ----------------------------------------------------------------


def test_a_transient_provider_error_is_retried_per_the_policy_then_the_workflow_stays_put(db):
    for error, category, max_attempts in [
        (LLMRateLimitError("slow down"), ReviewFailureCategory.RATE_LIMITED, 5),
        (LLMTimeoutError("timed out"), ReviewFailureCategory.TIMEOUT, 2),
        (LLMServerError("HTTP 500"), ReviewFailureCategory.LLM_API_ERROR, 3),
        (LLMProviderError("odd"), ReviewFailureCategory.LLM_API_ERROR, 3),
    ]:
        world = ReviewWorld(db)
        step, fake, sleeps = make_step(world, [error] * max_attempts)  # one more would succeed
        valid_before = len(valid_checkpoints(db, world))

        result = step.run(world.workflow_id)

        # the policy's attempt count (retry_policy.yaml) and its backoff, nothing more
        assert len(fake.calls) == max_attempts
        assert len(sleeps) == max_attempts - 1 and all(s > 0 for s in sleeps)
        assert sleeps == sorted(sleeps)  # exponential backoff
        assert (
            result.outcome is ReviewOutcome.STALLED and result.step_outcome is StepOutcome.STALLED
        )
        assert result.category == category.value and result.decision is None
        # still REVIEW_RUNNING, nothing stored, previous valid checkpoint intact
        db.refresh(world.workflow)
        assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING
        assert reviews(db, world) == []
        assert len(valid_checkpoints(db, world)) == valid_before
        # the failure is recorded, with its category, and says it can be resumed
        (stalled,) = events(db, world, AuditEventType.FAILURE, "review_stalled")
        assert stalled.event_metadata["category"] == category.value
        assert stalled.event_metadata["resumable"] is True
        assert stalled.event_metadata["attempts"] == max_attempts
        assert len(events(db, world, AuditEventType.RETRY, "review_retry")) == max_attempts - 1
        last = CheckpointService(db).list_for_workflow(world.workflow_id)[-1]
        assert last.status is CheckpointStatus.FAILED and last.state is WorkflowState.REVIEW_RUNNING


def test_a_stalled_review_is_resumed_by_calling_the_step_again(db: Session) -> None:
    world = ReviewWorld(db)
    step, fake, _ = make_step(world, [LLMTimeoutError("t")] * 2 + [dumps(findings("passed"))])

    first = step.run(world.workflow_id)
    second = step.run(world.workflow_id)

    assert first.outcome is ReviewOutcome.STALLED
    assert second.outcome is ReviewOutcome.PASSED and second.step_outcome is StepOutcome.ROUTED
    assert len(fake.calls) == 3
    assert len(reviews(db, world)) == 1


def test_a_transient_error_that_clears_up_is_just_retried(db: Session) -> None:
    world = ReviewWorld(db)
    step, fake, sleeps = make_step(
        world, [LLMRateLimitError("x"), LLMRateLimitError("x"), dumps(findings("passed"))]
    )

    result = step.run(world.workflow_id)

    assert result.outcome is ReviewOutcome.PASSED and len(fake.calls) == 3 and len(sleeps) == 2
    assert result.category is None


def failure_asserts(db: Session, world: ReviewWorld, result, category: str) -> None:
    """What every route to FAILED must leave behind."""
    assert result.outcome is ReviewOutcome.FAILED and result.category == category
    assert result.to_state is WorkflowState.FAILED
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.FAILED
    assert reviews(db, world) == []  # nothing was stored as a review
    (route,) = routed(db, world)
    assert route.event_metadata["category"] == category  # every route audits its category
    assert route.event_metadata["outcome"] == "failed"
    transition = [
        e
        for e in AuditService(db).list_for_workflow(world.workflow_id)
        if e.event_type is AuditEventType.STATE_TRANSITIONED
        and (e.event_metadata or {}).get("to_state") == "FAILED"
    ]
    assert transition and (transition[-1].event_metadata or {})["failure_category"] == category
    # the previous valid state is preserved: a FAILED checkpoint says where it came from, and
    # the earlier VALID checkpoints are untouched (the latest VALID one is still REVIEW_RUNNING)
    checkpoints = CheckpointService(db).list_for_workflow(world.workflow_id)
    assert checkpoints[-1].status is CheckpointStatus.FAILED
    context = checkpoints[-1].orchestrator_context or {}
    assert context["last_valid_state"] == "REVIEW_RUNNING"
    assert context["failure_category"] == category
    assert all(c.state is not WorkflowState.FAILED for c in valid_checkpoints(db, world))


def test_invalid_output_after_the_reviewers_own_retries_fails_the_workflow(db: Session) -> None:
    world = ReviewWorld(db)
    step, fake, sleeps = make_step(world, ["not json"] * 3)

    result = step.run(world.workflow_id)

    failure_asserts(db, world, result, "INVALID_OUTPUT")
    assert len(fake.calls) == 3 and sleeps == []  # the Reviewer's retries, not the step's


def test_a_guardrail_violation_after_the_reviewers_own_retries_fails_the_workflow(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    contradiction = dumps(findings("passed", blocking_issues=[issue("B1")]))
    step, fake, _ = make_step(world, [contradiction] * 3)

    result = step.run(world.workflow_id)

    failure_asserts(db, world, result, "GUARDRAIL_VIOLATION")
    assert len(fake.calls) == 3


@pytest.mark.parametrize(
    "ci_outcomes",
    [{"npm test": FAILING_TEST}],
    ids=["a required check failed"],
)
def test_ci_that_did_not_pass_fails_the_workflow_and_nothing_runs(
    db: Session, ci_outcomes: dict
) -> None:
    world = ReviewWorld(db, ci_outcomes=ci_outcomes)
    step, fake, _ = make_step(world, [dumps(findings("passed"))])

    result = step.run(world.workflow_id)

    failure_asserts(db, world, result, "CI_GATE_NOT_PASSED")
    assert fake.calls == []  # not a single model call


def test_an_independence_violation_fails_the_workflow_without_a_retry(db: Session) -> None:
    world = ReviewWorld(db, engineering_model=("fake", "fake/reviewer-model"))
    step, fake, sleeps = make_step(world, [dumps(findings("passed"))])

    result = step.run(world.workflow_id)

    failure_asserts(db, world, result, "INDEPENDENCE_POLICY_VIOLATION")
    assert fake.calls == [] and sleeps == []


def test_a_transient_diff_failure_is_retried_after_a_wait(db: Session) -> None:
    world = ReviewWorld(db)
    transient = DiffUnavailableError(DiffFailureReason.TRANSIENT, "rate limited", retryable=True)
    source = FakeDiffSource(failures=[transient])
    step, fake, sleeps = make_step(world, [dumps(findings("passed"))], diff_source=source)

    result = step.run(world.workflow_id)

    assert result.outcome is ReviewOutcome.PASSED
    assert len(source.calls) == 2 and len(fake.calls) == 1
    assert len(sleeps) == 1 and 5.0 <= sleeps[0] <= 10.0  # the stage plan's first wait
    (retry,) = events(db, world, AuditEventType.RETRY, "review_retry")
    assert retry.event_metadata["category"] == "DIFF_UNAVAILABLE"
    assert retry.event_metadata["max_attempts"] == DEFAULT_STAGE_RETRY.max_attempts


def git_clone_failure() -> DiffUnavailableError:
    return DiffUnavailableError(
        DiffFailureReason.TRANSIENT,
        "git clone failed (exit 128)",
        retryable=True,
        details={
            "gitlab_category": "NETWORK_ERROR",
            "command": ["git", "clone", "https://gitlab.example/x.git", "repo"],
            "returncode": 128,
            "stderr": "Cloning into 'repo'...\nfatal: early EOF",
        },
    )


def test_a_diff_that_stays_unavailable_pauses_the_review_instead_of_failing(
    db: Session,
) -> None:
    """A temporary cause never ends the workflow: after the stage plan it pauses in place, with
    git's evidence, and the failure card says paused in Review (not CI, not failed)."""
    from gtaf_factory.cli.stages import failure_report
    from gtaf_factory.orchestrator.transient import paused_stage

    world = ReviewWorld(db)
    attempts = DEFAULT_STAGE_RETRY.max_attempts
    source = FakeDiffSource(failures=[git_clone_failure() for _ in range(attempts)])
    step, fake, sleeps = make_step(world, [dumps(findings("passed"))], diff_source=source)

    result = step.run(world.workflow_id)

    assert result.outcome is ReviewOutcome.STALLED and result.category == "DIFF_UNAVAILABLE"
    assert result.to_state is WorkflowState.REVIEW_RUNNING
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING
    assert len(source.calls) == attempts and fake.calls == []
    assert len(sleeps) == attempts - 1  # a wait before each retry
    assert routed(db, world) == []  # nothing was routed: the workflow did not move
    (paused,) = events(db, world, AuditEventType.FAILURE, "stage_paused")
    assert paused.event_metadata["stage"] == "review"
    assert paused.event_metadata["details"]["returncode"] == 128
    (refused, *_) = events(db, world, AuditEventType.REVIEW_FAILED, "review_refused")
    assert refused.event_metadata["details"]["returncode"] == 128

    pause = paused_stage(db, world.workflow_id)
    assert pause is not None and pause["stage"] == "review" and pause["attempts"] == attempts
    assert pause["reason"] == "TRANSIENT" and "early EOF" in pause["diagnostics"]["stderr"]

    report = failure_report(db, world.workflow_id)
    assert report is not None and report["kind"] == "stage"
    assert report["stage"] == "review" and report["paused"] is True
    assert report["headline"].startswith("The workflow paused in Review:")
    assert report["diagnostics"]["exit_code"] == 128
    assert "early EOF" in report["diagnostics"]["error_output"]
    assert "git clone" in report["diagnostics"]["command"]


def test_a_paused_review_goes_on_when_the_step_runs_again(db: Session) -> None:
    from gtaf_factory.orchestrator.transient import paused_stage

    world = ReviewWorld(db)
    attempts = DEFAULT_STAGE_RETRY.max_attempts
    source = FakeDiffSource(failures=[git_clone_failure() for _ in range(attempts)])
    step, fake, _ = make_step(world, [dumps(findings("passed"))], diff_source=source)
    assert step.run(world.workflow_id).outcome is ReviewOutcome.STALLED

    result = step.run(world.workflow_id)  # GitLab is reachable again

    assert result.outcome is ReviewOutcome.PASSED and len(fake.calls) == 1
    assert paused_stage(db, world.workflow_id) is None  # the pause is over


def test_a_diff_failure_that_cannot_change_fails_with_its_evidence(db: Session) -> None:
    from gtaf_factory.cli.stages import failure_report

    world = ReviewWorld(db)
    denied = DiffUnavailableError(
        DiffFailureReason.PERMISSION_DENIED,
        "git clone failed (exit 128)",
        details={"returncode": 128, "stderr": "remote: HTTP Basic: Access denied"},
    )
    step, _fake, sleeps = make_step(
        world, [dumps(findings("passed"))], diff_source=FakeDiffSource(failures=[denied])
    )

    result = step.run(world.workflow_id)

    failure_asserts(db, world, result, "DIFF_UNAVAILABLE")
    assert sleeps == []
    report = failure_report(db, world.workflow_id)
    assert report is not None and report["stage"] == "review" and report["paused"] is False
    assert report["what"]["attempts"] == 1 and report["what"]["reason"] == "PERMISSION_DENIED"
    assert "Access denied" in report["diagnostics"]["error_output"]


@pytest.mark.parametrize(
    "reason",
    [
        DiffFailureReason.HEAD_MISMATCH,
        DiffFailureReason.PERMISSION_DENIED,
        DiffFailureReason.BRANCH_NOT_FOUND,
    ],
)
def test_a_diff_failure_that_retrying_cannot_change_is_not_retried(
    db: Session, reason: DiffFailureReason
) -> None:
    world = ReviewWorld(db)
    source = FakeDiffSource(failures=[DiffUnavailableError(reason, "no", retryable=False)])
    step, _fake, _ = make_step(world, [dumps(findings("passed"))], diff_source=source)

    result = step.run(world.workflow_id)

    failure_asserts(db, world, result, "DIFF_UNAVAILABLE")
    assert len(source.calls) == 1
    assert reason.value in (result.error or "")


def test_the_step_refuses_a_workflow_that_is_not_in_review_running(db: Session) -> None:
    world = ReviewWorld(db, state=WorkflowState.CI_RUNNING)
    step, fake, _ = make_step(world, [dumps(findings("passed"))])

    with pytest.raises(ReviewStepError, match="REVIEW_RUNNING"):
        step.run(world.workflow_id)

    assert fake.calls == []


# ----- idempotency and resume ---------------------------------------------------------------------


def snapshot(db: Session, world: ReviewWorld) -> dict:
    """What exists upstream of the review: ids, versions and content hashes."""
    rows = ArtefactService(db).get_for_workflow(world.workflow_id)
    return {
        (a.type, a.artefact_id, a.version): a.content_hash
        for a in rows
        if a.type is not ArtefactType.REVIEW_REPORT
    }


def test_a_second_review_call_for_the_same_run_reuses_the_stored_review(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(findings("passed")), dumps(findings("passed"))])

    first = service.run(world.workflow_id)
    second = service.run(world.workflow_id)

    assert not first.reused and second.reused and second.attempts == 0
    assert second.review_artefact.id == first.review_artefact.id  # the very same row
    assert second.content == first.content and second.decision == "passed"
    assert len(fake.calls) == 1  # the model was not called again
    assert len(reviews(db, world)) == 1  # and nothing was stored
    (reuse,) = events(db, world, AuditEventType.REVIEW_COMPLETED, "review_reused")
    assert reuse.event_metadata["reused"] is True
    assert reuse.event_metadata["artefact_id"] == str(first.review_artefact.artefact_id)
    assert reuse.event_metadata["iteration"] == 1
    assert len(events(db, world, AuditEventType.AGENT_EXECUTION_STARTED)) == 2  # (engineer + 1)


def test_a_new_engineering_run_gets_its_own_review(db: Session) -> None:
    from datetime import timedelta

    from tests.validation_engine.support import record_ci

    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(findings("passed")), dumps(findings("passed"))])
    service.run(world.workflow_id)

    run2 = world.add_engineering_run(2)
    run2.created_at = world.run.created_at + timedelta(minutes=1)
    record_ci(db, world.workflow, run2, 2)
    second = service.run(world.workflow_id)

    assert not second.reused and len(fake.calls) == 2
    assert sorted(r.version for r in reviews(db, world)) == [1, 2]


def test_calling_the_step_twice_stores_one_review_and_changes_nothing_the_second_time(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    step, fake, _ = make_step(world, [dumps(changes_required_findings())])

    first = step.run(world.workflow_id)
    state_events = len(AuditService(db).list_for_workflow(world.workflow_id))
    second = step.run(world.workflow_id)

    assert first.step_outcome is StepOutcome.ROUTED
    assert second.step_outcome is StepOutcome.ALREADY_ROUTED
    assert second.outcome is ReviewOutcome.CHANGES_REQUIRED
    assert len(fake.calls) == 1 and len(reviews(db, world)) == 1
    assert len(AuditService(db).list_for_workflow(world.workflow_id)) == state_events


def test_resuming_after_a_crash_between_the_review_and_the_routing_reuses_the_review(
    db: Session,
) -> None:
    """The review was stored, then the process died before the workflow was routed: the workflow
    is still in REVIEW_RUNNING. Re-entering the step reuses the review (no model call) and routes
    on it, and nothing upstream is regenerated."""
    world = ReviewWorld(db)
    service, fake, _ = world.service(
        [dumps(changes_required_findings())], diff_source=FakeDiffSource()
    )
    stored = service.run(world.workflow_id)  # ... the crash happens here
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING
    upstream = snapshot(db, world)
    step = ReviewStepService(db, service, sleep=lambda s: None)

    result = step.run(world.workflow_id)

    assert result.reused and result.outcome is ReviewOutcome.CHANGES_REQUIRED
    assert result.review_artefact_id == str(stored.review_artefact.artefact_id)
    assert result.to_state is WorkflowState.CHANGES_REQUIRED
    assert len(fake.calls) == 1  # no second model call
    assert len(reviews(db, world)) == 1
    assert snapshot(db, world) == upstream  # story, design, run, CI: same rows, same hashes
    assert routed(db, world)[0].event_metadata["reused"] is True


def test_resuming_with_no_review_yet_runs_a_fresh_one_and_regenerates_nothing_upstream(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    upstream = snapshot(db, world)
    step, fake, _ = make_step(world, [dumps(findings("passed"))])

    result = step.run(world.workflow_id)

    assert not result.reused and result.outcome is ReviewOutcome.PASSED
    assert len(fake.calls) == 1
    assert snapshot(db, world) == upstream
    kinds = {a.type for a in ArtefactService(db).get_for_workflow(world.workflow_id)}
    assert kinds == {
        ArtefactType.RESEARCH,
        ArtefactType.USER_STORY,
        ArtefactType.DESIGN,
        ArtefactType.ENGINEERING_RUN,
        ArtefactType.CODE_EXECUTION_RESULT,
        ArtefactType.CI_RESULT,
        ArtefactType.REVIEW_REPORT,
    }


def test_the_graph_node_resumes_in_review_running_without_regenerating_anything(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(findings("passed"))], diff_source=FakeDiffSource())
    service.run(world.workflow_id)  # the review exists, the workflow was never routed
    upstream = snapshot(db, world)
    step = ReviewStepService(db, service, sleep=lambda s: None)
    deps = GraphDeps(None, None, None, None, review_step_service=step)  # type: ignore[arg-type]
    graph = build_delivery_graph(deps, InMemorySaver(), start="review")  # type: ignore[arg-type]

    # CI and engineering steps are absent from deps: re-entering at review needs neither
    final = _invoke(graph, world)

    assert final["review_outcome"] == "passed" and final["review_decision"] == "passed"
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_PASSED
    assert len(fake.calls) == 1 and len(reviews(db, world)) == 1
    assert snapshot(db, world) == upstream


def _invoke(graph, world: ReviewWorld) -> dict:
    config = run_config(str(world.workflow_id))
    return graph.invoke({"workflow_id": str(world.workflow_id)}, config)
