"""``run_review`` end to end with a fake LLM: real database, real artefact store, real CI gate.

Covers the verdicts (clean, missing criterion, security), the retry/correction behaviour and
categorised failures (state preserved), the fail-closed preconditions and guardrails, and what
is persisted: artefact version, parents, prompt version, execution tokens and cost, audit events.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.agent_execution import AgentExecutionStatus
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMProviderError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.integrations.llm.types import LLMRole
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.review import (
    ReviewFailureCategory,
    ReviewGenerationFailedError,
    ReviewInputError,
    ReviewNotAllowedError,
    run_review,
)
from gtaf_factory.prompts.reviewer import CURRENT_PROMPT_VERSION
from gtaf_factory.sandbox.errors import docker_failure
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.schemas.review import ReviewArtefact
from gtaf_factory.validation_engine.gate import GateDecision, GateOutcome
from tests.review.support import (
    CRITERIA,
    ENGINEER_CLAIMS,
    HEAD_SHA,
    ReviewWorld,
    changes_required_findings,
    concern,
    dumps,
    file_diff,
    findings,
    issue,
    make_diff_result,
    not_met,
    sandbox_result,
)
from tests.validation_engine.support import record_ci

FAILING_TEST = sandbox_result(
    SandboxStatus.FAILED, exit_code=1, stderr="FAIL test_app.py::test_past_date - AssertionError"
)


def events(db: Session, world: ReviewWorld, kind: AuditEventType):
    found = AuditService(db).list_for_workflow(world.workflow_id)
    return [e for e in found if e.event_type is kind]


def reviewer_executions(world: ReviewWorld):
    """The Reviewer's executions (the world also holds the Engineering run's)."""
    return [e for e in world.workflow.agent_executions if e.agent_type == "reviewer"]


def review_artefacts(db: Session, world: ReviewWorld):
    found = ArtefactService(db).get_for_workflow(world.workflow_id)
    return [a for a in found if a.type is ArtefactType.REVIEW_REPORT]


def assert_state_intact(db: Session, world: ReviewWorld, checkpoints_before: int) -> None:
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING
    assert len(CheckpointService(db).list_for_workflow(world.workflow_id)) == checkpoints_before


# ----- verdicts ---------------------------------------------------------------------------------


def test_a_clean_change_passes(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, source = world.service([dumps(findings("passed"))])

    result = service.run(world.workflow_id)

    assert result.decision == "passed" and result.attempts == 1 and result.iteration == 1
    assert result.content["blocking_issues"] == []
    ReviewArtefact.model_validate(result.content)  # schema-valid
    assert len(fake.calls) == 1
    assert source.calls == [(world.workflow_id, world.run.artefact_id, 120_000)]


def test_a_missing_acceptance_criterion_gives_changes_required_with_a_blocking_issue(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    service, _fake, _ = world.service([dumps(changes_required_findings())])

    result = service.run(world.workflow_id)

    assert result.decision == "changes_required"
    assert [i["id"] for i in result.content["blocking_issues"]] == ["B1"]
    assert result.content["blocking_issues"][0]["suggested_fix"]
    verdicts = {r["criterion_id"]: r["verdict"] for r in result.content["criteria_results"]}
    assert verdicts == {"AC1": "met", "AC2": "met", "AC3": "not_met"}


def test_a_security_issue_is_reported_as_blocking(db: Session) -> None:
    world = ReviewWorld(db)
    answer = findings(
        "changes_required",
        security_concerns=[concern("S1")],
        summary="AC1-AC3 are met, but the query is injectable. CI passed.",
    )
    service, _fake, _ = world.service([dumps(answer)])

    result = service.run(world.workflow_id)

    assert result.decision == "changes_required"
    (found,) = result.content["security_concerns"]
    assert found["blocking"] is True and found["suggested_fix"]


def test_a_failed_decision_is_accepted_with_its_blocking_issue(db: Session) -> None:
    world = ReviewWorld(db)
    answer = findings(
        "failed",
        criteria_results=[not_met(1), not_met(2), not_met(3)],
        blocking_issues=[issue("B1", description="The change is unrelated to US-001.")],
    )
    service, _, _ = world.service([dumps(answer)])

    assert service.run(world.workflow_id).decision == "failed"


# ----- what the model is shown -------------------------------------------------------------------


def test_the_prompt_has_the_review_inputs_and_none_of_the_engineers_own_claims(
    db: Session,
) -> None:
    world = ReviewWorld(db, iteration=1)
    service, fake, _ = world.service([dumps(findings())])

    service.run(world.workflow_id)

    system, user = (m.content for m in fake.calls[0])
    for number, criterion in enumerate(CRITERIA, start=1):
        assert f"AC{number}: {criterion}" in user
    assert "Readers who miss a session cannot move it" in user  # the original problem
    assert "return 'app.py'" in user  # the diff
    assert "CI PASSED: all 2 required checks passed" in user
    assert "iteration: 1" in user
    assert "Checks run (cite these names as evidence): lint (required): passed" in user
    assert "test (required): passed" in user
    # the model is not asked to echo identifiers: they are added for it
    assert "review_id" not in user and str(world.run.artefact_id) not in user
    for claim in ENGINEER_CLAIMS.values():
        assert claim not in user and claim not in system
    assert "SUCCEEDED" not in user and "ai-factory/US-001" not in user  # run record not leaked
    assert "source_story_id" not in user  # reference ids are stripped from the design


def test_a_diff_over_budget_is_marked_incomplete_in_the_prompt_and_the_audit_event(
    db: Session,
) -> None:
    big = file_diff(
        "test_app.py", patch="".join(f"+line {i}\n" for i in range(2000)), additions=2000
    )
    small = file_diff("app.py", additions=1)
    world = ReviewWorld(db)
    service, fake, _ = world.service(
        [dumps(findings())],
        diff=make_diff_result(files=[big, small]),
        review_max_diff_bytes=230,
    )

    service.run(world.workflow_id)

    user = fake.calls[0][1].content
    assert "[DIFF INCOMPLETE]" in user and "[DIFF COMPLETE]" not in user
    assert 'Files whose patch is omitted entirely: ["test_app.py"]' in user
    (started,) = events(db, world, AuditEventType.REVIEW_STARTED)
    manifest_diff = started.event_metadata["manifest"]["diff"]
    assert manifest_diff["truncated"] is True and manifest_diff["omitted_files"] == ["test_app.py"]
    assert manifest_diff["budget_bytes"] == 230


def test_a_failed_ci_result_is_shown_to_the_reviewer_when_the_gate_is_stubbed_open(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ReviewWorld(db, ci_outcomes={"npm test": FAILING_TEST})
    _open_the_gate(monkeypatch, world)
    service, fake, _ = world.service([dumps(changes_required_findings())])

    service.run(world.workflow_id)

    user = fake.calls[0][1].content
    assert "CI status: FAILED" in user and "test_past_date" in user


# ----- persistence and traceability -------------------------------------------------------------


def test_the_review_is_stored_versioned_traceable_and_costed(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(findings("passed"))])

    result = service.run(world.workflow_id)

    review = result.review_artefact
    assert review.type is ArtefactType.REVIEW_REPORT and review.version == 1
    assert review.produced_by == "reviewer"
    assert review.prompt_version == CURRENT_PROMPT_VERSION == "reviewer-v11"
    assert review.model_provider == "fake/fake/reviewer-model"
    assert review.content_hash and review.execution_id == result.execution_id
    # parents: story -> design -> engineering run -> ci_result (lineage ids)
    assert review.parent_ids == [
        str(world.story.artefact_id),
        str(world.design.artefact_id),
        str(world.run.artefact_id),
        str(world.ci.artefact_id),
    ]
    # identity comes from the orchestration layer, not the model (it was never asked for it)
    assert result.content["review_id"] == "REV-001"
    assert result.content["source_engineering_run_id"] == str(world.run.artefact_id)

    execution = reviewer_executions(world)[0]
    assert execution.agent_type == "reviewer" and execution.status is AgentExecutionStatus.SUCCEEDED
    assert (execution.model, execution.provider) == ("fake/reviewer-model", "fake")
    assert (execution.input_tokens, execution.output_tokens) == (42, 17)
    assert execution.estimated_cost == Decimal("0.002")
    assert execution.completed_at is not None and execution.started_at is not None
    assert execution.output_artefact_ids == [str(review.artefact_id)]
    assert execution.input_artefact_ids == review.parent_ids
    assert (result.input_tokens, result.output_tokens, result.estimated_cost) == (
        42,
        17,
        Decimal("0.002"),
    )
    assert len(fake.calls) == 1


def test_started_and_completed_audit_events_carry_iteration_decision_and_manifest(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    service, _fake, _ = world.service([dumps(changes_required_findings())])
    result = service.run(world.workflow_id)

    (started,) = events(db, world, AuditEventType.REVIEW_STARTED)
    (completed,) = events(db, world, AuditEventType.REVIEW_COMPLETED)

    assert started.actor_type is AuditActorType.AGENT and started.actor_id == "reviewer"
    assert started.event_metadata["iteration"] == 1
    assert started.event_metadata["review_id"] == "REV-001"
    assert started.event_metadata["prompt_version"] == "reviewer-v11"
    assert len(started.event_metadata["context_sha256"]) == 64
    meta = completed.event_metadata
    assert meta["iteration"] == 1 and meta["decision"] == "changes_required"
    assert meta["artefact_id"] == str(result.review_artefact.artefact_id)
    assert meta["artefact_version"] == 1 and meta["attempts"] == 1
    assert meta["blocking_issues"] == 1 and meta["review_id"] == "REV-001"
    assert meta["criteria"] == 3 and meta["schema_version"] == "review/2"
    assert meta["ci_result_artefact_id"] == str(world.ci.artefact_id)
    assert meta["context_sha256"] == started.event_metadata["context_sha256"]
    roles = {a["role"]: a for a in meta["manifest"]["artefacts"]}
    assert roles["story"]["artefact_id"] == str(world.story.artefact_id)
    assert roles["ci_result"]["version"] == world.ci.version
    assert roles["engineering_run"]["version"] == world.run.version
    assert set(roles) == {"problem", "story", "design", "engineering_run", "ci_result"}
    assert result.manifest == meta["manifest"]
    # the review's own audit trail is reachable through the artefact id
    trail = AuditService(db).list_for_artefact(result.review_artefact.artefact_id)
    assert any(e.event_type is AuditEventType.REVIEW_COMPLETED for e in trail)


def test_the_chain_story_design_run_ci_review_is_walkable_in_both_directions(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    service, _fake, _ = world.service([dumps(findings())])
    review = service.run(world.workflow_id).review_artefact
    artefacts = ArtefactService(db)

    parents = artefacts.get_parents(review.artefact_id)
    assert [p.type for p in parents] == [
        ArtefactType.USER_STORY,
        ArtefactType.DESIGN,
        ArtefactType.ENGINEERING_RUN,
        ArtefactType.CI_RESULT,
    ]
    for ancestor in (world.story, world.design, world.run, world.ci):
        children = artefacts.get_children(ancestor.artefact_id)
        assert review.artefact_id in {c.artefact_id for c in children}, ancestor.type
    # and the links between the earlier links of the chain are intact
    assert world.design.artefact_id in {
        c.artefact_id for c in artefacts.get_children(world.story.artefact_id)
    }
    assert world.ci.parent_ids == [str(world.run.artefact_id)]


def test_a_later_iteration_is_a_new_version_of_the_review_with_its_own_parents(
    db: Session,
) -> None:
    world = ReviewWorld(db, iteration=1)
    service, _fake, _ = world.service([dumps(changes_required_findings()), dumps(findings())])
    first = service.run(world.workflow_id)

    run2 = world.add_engineering_run(2)
    ci2 = record_ci(db, world.workflow, run2, 2).ci_result
    second = service.run(world.workflow_id)  # default: the current iteration

    assert first.iteration == 1 and second.iteration == 2
    assert second.review_artefact.artefact_id == first.review_artefact.artefact_id
    assert (first.review_artefact.version, second.review_artefact.version) == (1, 2)
    assert second.content["review_id"] == "REV-002"
    assert second.review_artefact.parent_ids == [
        str(world.story.artefact_id),
        str(world.design.artefact_id),
        str(run2.artefact_id),
        str(ci2.artefact_id),
    ]
    assert second.content["source_engineering_run_id"] == str(run2.artefact_id)
    completed = events(db, world, AuditEventType.REVIEW_COMPLETED)
    assert [e.event_metadata["iteration"] for e in completed] == [1, 2]
    assert [e.event_metadata["artefact_version"] for e in completed] == [1, 2]


def test_run_review_builds_the_reviewers_own_provider_and_commits_nothing_else(
    db: Session,
) -> None:
    """The public entry point: the LLM is injectable; no state transition happens."""
    world = ReviewWorld(db)
    _service, fake, source = world.service([dumps(findings())])
    transitions_before = len(events(db, world, AuditEventType.STATE_TRANSITIONED))

    result = run_review(
        db,
        world.workflow_id,
        1,
        diff_source=source,
        llm=fake,
        config=_service._config,
    )

    assert result.decision == "passed"
    assert fake.temperatures == [_service._config.reviewer_temperature]
    assert len(events(db, world, AuditEventType.STATE_TRANSITIONED)) == transitions_before
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING


# ----- retries, corrections and categorised failures ---------------------------------------------


def test_malformed_json_is_corrected_on_a_retry(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service(["Sure, here is my review:", dumps(findings())])

    result = service.run(world.workflow_id)

    assert result.attempts == 2 and len(fake.calls) == 2
    second = fake.calls[1]
    assert [m.role for m in second] == [
        LLMRole.SYSTEM,
        LLMRole.USER,
        LLMRole.ASSISTANT,
        LLMRole.USER,
    ]
    assert second[2].content == "Sure, here is my review:"
    assert "not valid JSON" in second[3].content
    (retry,) = events(db, world, AuditEventType.RETRY)
    assert retry.event_metadata["attempt"] == 1
    assert retry.event_metadata["details"][0]["code"] == "malformed_json"
    assert reviewer_executions(world)[0].retry_count == 1
    # tokens and cost cover both attempts
    assert (result.input_tokens, result.output_tokens) == (84, 34)
    assert result.estimated_cost == Decimal("0.004")


def test_invalid_output_exhausts_the_retries_and_fails_with_a_category_state_preserved(db):
    for bad, path, code in [
        ("not json at all", "<root>", "malformed_json"),
        (dumps(findings(blocking_issues="none")), "blocking_issues", "invalid_type"),
        (dumps(findings(decision="looks_good_to_me")), "decision", "invalid_enum"),
        (dumps(findings(confidence=0.9)), "confidence", "unknown_field"),
        (dumps(findings(summary="")), "summary", "invalid_type"),
    ]:
        world = ReviewWorld(db)
        checkpoints = len(CheckpointService(db).list_for_workflow(world.workflow_id))
        service, fake, _ = world.service([bad, bad, bad], retries=2)

        with pytest.raises(ReviewGenerationFailedError) as raised:
            service.run(world.workflow_id)

        error = raised.value
        assert error.category is ReviewFailureCategory.INVALID_OUTPUT
        assert error.attempts == 3 and len(fake.calls) == 3
        assert error.workflow_id == world.workflow_id and error.iteration == 1
        assert [(e["path"], e["code"]) for e in error.errors][0] == (path, code)
        # the validation errors are stored: execution, retry events and the failure event
        execution = reviewer_executions(world)[0]
        assert execution.status is AgentExecutionStatus.FAILED
        assert execution.retry_count == 2
        assert execution.error_message is not None
        assert "INVALID_OUTPUT" in execution.error_message and code in execution.error_message
        assert (execution.input_tokens, execution.output_tokens) == (126, 51)
        assert execution.estimated_cost == Decimal("0.006")
        assert len(events(db, world, AuditEventType.RETRY)) == 2
        (failed,) = events(db, world, AuditEventType.REVIEW_FAILED)
        assert failed.event_metadata["category"] == "INVALID_OUTPUT"
        assert failed.event_metadata["attempts"] == 3 and failed.event_metadata["iteration"] == 1
        assert failed.event_metadata["errors"][0]["code"] == code
        # nothing was stored as a review, and the workflow is exactly where it was
        assert review_artefacts(db, world) == []
        assert events(db, world, AuditEventType.REVIEW_COMPLETED) == []
        assert_state_intact(db, world, checkpoints)


def test_a_provider_failure_fails_at_once_with_the_policys_category(db):
    for error, category in [
        (LLMRateLimitError("rate limited"), ReviewFailureCategory.RATE_LIMITED),
        (LLMTimeoutError("timed out"), ReviewFailureCategory.TIMEOUT),
        (LLMServerError("HTTP 500"), ReviewFailureCategory.LLM_API_ERROR),
        (LLMAuthenticationError("bad key"), ReviewFailureCategory.LLM_API_ERROR),
        (LLMProviderError("something else"), ReviewFailureCategory.LLM_API_ERROR),
    ]:
        world = ReviewWorld(db)
        checkpoints = len(CheckpointService(db).list_for_workflow(world.workflow_id))
        service, fake, _ = world.service([error, dumps(findings())])

        with pytest.raises(ReviewGenerationFailedError) as raised:
            service.run(world.workflow_id)

        assert raised.value.category is category
        assert raised.value.attempts == 1 and len(fake.calls) == 1
        assert reviewer_executions(world)[0].status is AgentExecutionStatus.FAILED
        assert events(db, world, AuditEventType.RETRY) == []
        (failed,) = events(db, world, AuditEventType.REVIEW_FAILED)
        assert failed.event_metadata["category"] == category.value
        assert review_artefacts(db, world) == []
        assert_state_intact(db, world, checkpoints)


# ----- guardrails --------------------------------------------------------------------------------


def test_passed_with_blocking_issues_is_rejected_then_corrected(db: Session) -> None:
    world = ReviewWorld(db)
    contradiction = dumps(findings("passed", blocking_issues=[issue("B1")]))
    service, fake, _ = world.service([contradiction, dumps(changes_required_findings())])

    result = service.run(world.workflow_id)

    assert result.decision == "changes_required" and result.attempts == 2
    assert "passed_with_blocking_issues" in fake.calls[1][3].content  # fed back to the model
    (retry,) = events(db, world, AuditEventType.RETRY)
    assert retry.event_metadata["details"][0]["code"] == "passed_with_blocking_issues"
    assert [a.content["decision"] for a in review_artefacts(db, world)] == ["changes_required"]


def test_passed_with_blocking_issues_is_never_stored_even_if_the_model_insists(
    db: Session,
) -> None:
    world = ReviewWorld(db)
    checkpoints = len(CheckpointService(db).list_for_workflow(world.workflow_id))
    contradiction = dumps(findings("passed", blocking_issues=[issue("B1")]))
    service, _fake, _ = world.service([contradiction] * 3)

    with pytest.raises(ReviewGenerationFailedError) as raised:
        service.run(world.workflow_id)

    assert raised.value.category is ReviewFailureCategory.GUARDRAIL_VIOLATION
    assert raised.value.errors[0]["code"] == "passed_with_blocking_issues"
    assert review_artefacts(db, world) == []
    assert_state_intact(db, world, checkpoints)


def _open_the_gate(monkeypatch: pytest.MonkeyPatch, world: ReviewWorld) -> None:
    """Make the CI gate say 'passed' for a CI result that actually shows a failure.

    The gate is the first line of defence and cannot be fooled by the model. This stub models
    the gate being wrong (a bug, a race) to prove the second line holds on its own: the guardrail
    reads the CI result that went into the context, not the gate and not the model.
    """
    decision = GateDecision(
        outcome=GateOutcome.PASSED,
        reason="stubbed open",
        iteration=1,
        ci_result_artefact_id=str(world.ci.artefact_id),
        ci_result_version=world.ci.version,
    )
    monkeypatch.setattr(
        "gtaf_factory.orchestrator.review.service.evaluate_workflow_gate", lambda *a, **k: decision
    )


def test_passed_is_never_accepted_against_a_failed_required_check(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ReviewWorld(db, ci_outcomes={"npm test": FAILING_TEST})
    checkpoints = len(CheckpointService(db).list_for_workflow(world.workflow_id))
    _open_the_gate(monkeypatch, world)
    service, fake, _ = world.service([dumps(findings("passed"))] * 3)

    with pytest.raises(ReviewGenerationFailedError) as raised:
        service.run(world.workflow_id)

    assert raised.value.category is ReviewFailureCategory.GUARDRAIL_VIOLATION
    assert raised.value.errors[0]["code"] == "passed_with_ci_not_passed"
    assert "test" in raised.value.errors[0]["message"]
    assert len(fake.calls) == 3
    assert review_artefacts(db, world) == []
    assert_state_intact(db, world, checkpoints)


def test_a_review_that_respects_the_failed_check_is_accepted(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ReviewWorld(db, ci_outcomes={"npm test": FAILING_TEST})
    _open_the_gate(monkeypatch, world)
    service, _fake, _ = world.service(
        [dumps(findings("passed")), dumps(changes_required_findings())]
    )

    result = service.run(world.workflow_id)

    assert result.decision == "changes_required" and result.attempts == 2


def test_changes_required_without_a_blocking_issue_is_rejected(db: Session) -> None:
    world = ReviewWorld(db)
    vague = dumps(findings("changes_required", summary="Needs work."))
    service, _fake, _ = world.service([vague] * 3)

    with pytest.raises(ReviewGenerationFailedError) as raised:
        service.run(world.workflow_id)

    assert raised.value.errors[0]["code"] == "blocking_issue_missing"


# ----- fail closed: no review unless CI passed ---------------------------------------------------

REFUSED_CI: dict[str, dict[str, Any]] = {
    "failed": dict(ci_outcomes={"npm test": FAILING_TEST}),
    "skipped": dict(
        ci_checks=("install: npm ci | , stop_on_failure: true", "test: npm test"),
        ci_outcomes={"npm ci": FAILING_TEST},
    ),
    "errored": dict(ci_outcomes={"npm run lint": docker_failure("docker is down")}),
    "missing": dict(record_ci_result=False),
}


def test_the_reviewer_refuses_to_run_when_the_ci_gate_did_not_pass(db):
    for case in sorted(REFUSED_CI):
        world = ReviewWorld(db, **REFUSED_CI[case])
        checkpoints = len(CheckpointService(db).list_for_workflow(world.workflow_id))
        service, fake, source = world.service([dumps(findings("passed"))])

        with pytest.raises(ReviewNotAllowedError) as raised:
            service.run(world.workflow_id)

        error = raised.value
        assert error.category is ReviewFailureCategory.CI_GATE_NOT_PASSED
        assert error.decision is not None and error.decision.outcome is not GateOutcome.PASSED
        # nothing ran: no model call, no diff retrieval, no execution, no review
        assert fake.calls == [] and source.calls == []
        assert reviewer_executions(world) == []
        assert review_artefacts(db, world) == []
        # ... and the refusal is on the audit trail
        (refusal,) = events(db, world, AuditEventType.REVIEW_FAILED)
        assert refusal.event_metadata["event"] == "review_refused"
        assert refusal.event_metadata["category"] == "CI_GATE_NOT_PASSED"
        assert refusal.event_metadata["gate"]["outcome"] == error.decision.outcome.value
        assert refusal.actor_type is AuditActorType.SYSTEM
        assert_state_intact(db, world, checkpoints)


def test_a_ci_result_that_judged_an_older_engineering_run_does_not_count(db: Session) -> None:
    world = ReviewWorld(db)
    newer = world.add_engineering_run(1)  # a newer run of the same iteration
    newer.created_at = world.run.created_at + timedelta(minutes=1)  # (same-transaction rows tie)
    db.flush()
    service, fake, _ = world.service([dumps(findings())])

    with pytest.raises(ReviewNotAllowedError) as raised:
        service.run(world.workflow_id)

    assert raised.value.category is ReviewFailureCategory.CI_GATE_NOT_PASSED
    assert "different engineering run" in str(raised.value)
    assert fake.calls == []


def test_the_reviewer_refuses_outside_review_running(db: Session) -> None:
    world = ReviewWorld(db, state=WorkflowState.CI_RUNNING)
    service, fake, source = world.service([dumps(findings())])

    with pytest.raises(ReviewNotAllowedError) as raised:
        service.run(world.workflow_id)

    assert raised.value.category is ReviewFailureCategory.INVALID_WORKFLOW_STATE
    assert fake.calls == [] and source.calls == []
    (refusal,) = events(db, world, AuditEventType.REVIEW_FAILED)
    assert refusal.event_metadata["category"] == "INVALID_WORKFLOW_STATE"
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.CI_RUNNING


def test_an_unknown_workflow_is_an_input_error(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service([dumps(findings())])

    with pytest.raises(ReviewInputError):
        service.run(uuid.uuid4())

    assert fake.calls == []


# ----- fail closed: the inputs must be real ------------------------------------------------------


def test_a_diff_that_cannot_be_retrieved_means_no_review(db: Session) -> None:
    world = ReviewWorld(db)
    service, fake, _ = world.service(
        [dumps(findings())], diff=RuntimeError("clone failed: token=glpat-SECRET0123456789")
    )

    with pytest.raises(ReviewInputError) as raised:
        service.run(world.workflow_id)

    assert raised.value.category is ReviewFailureCategory.DIFF_UNAVAILABLE
    assert "glpat-SECRET0123456789" not in str(raised.value)
    assert fake.calls == [] and reviewer_executions(world) == []
    (refusal,) = events(db, world, AuditEventType.REVIEW_FAILED)
    assert refusal.event_metadata["category"] == "DIFF_UNAVAILABLE"
    assert "glpat-SECRET0123456789" not in str(refusal.event_metadata)


def test_a_diff_of_a_different_commit_than_the_engineering_run_is_refused(db: Session) -> None:
    world = ReviewWorld(db)
    assert world.run.content["commit_sha"] == HEAD_SHA
    service, fake, _ = world.service([dumps(findings())], diff=make_diff_result(head_sha="c" * 40))

    with pytest.raises(ReviewInputError) as raised:
        service.run(world.workflow_id)

    assert raised.value.category is ReviewFailureCategory.DIFF_UNAVAILABLE
    assert "not of the engineering run's commit" in str(raised.value)
    assert fake.calls == []


def test_a_design_that_names_another_story_than_the_run_is_refused(db: Session) -> None:
    world = ReviewWorld(db)
    run = world.add_engineering_run(
        1, traceability={"story_artefact_id": str(uuid.uuid4()), "design_artefact_id": None}
    )
    run.created_at = world.run.created_at + timedelta(minutes=1)  # (same-transaction rows tie)
    db.flush()
    record_ci(db, world.workflow, run, 1)
    service, fake, _ = world.service([dumps(findings())])

    with pytest.raises(ReviewInputError) as raised:
        service.run(world.workflow_id)

    assert "different stories" in str(raised.value)
    assert fake.calls == []
