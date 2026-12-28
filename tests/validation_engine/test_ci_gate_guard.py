"""Enforcement in the transition layer: no path to review or review-passed without the CI gate."""

from __future__ import annotations

import pytest

from gtaf_factory.database.models import Workflow, WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.ci import (
    CI_GATED_STATES,
    CiGateNotPassedError,
    assert_ci_gate_passed,
    current_engineering_run,
)
from gtaf_factory.orchestrator.state_machine import (
    InvalidWorkflowTransitionError,
    WorkflowStateMachine,
    make_audit_listener,
)
from gtaf_factory.sandbox.errors import docker_failure
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.validation_engine import GateOutcome
from tests.validation_engine.support import record_ci, sandbox_result, set_state

FAILED = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="3 failing")


def rejections(db, workflow: Workflow) -> list[AuditEvent]:
    return [
        e
        for e in AuditService(db).list_for_workflow(workflow.workflow_id)
        if (e.event_metadata or {}).get("event") == "ci_gate_transition_rejected"
    ]


def machine(db) -> WorkflowStateMachine:
    return WorkflowStateMachine([make_audit_listener(db, actor_id="test")])


def refused(db, workflow: Workflow, target: WorkflowState) -> InvalidWorkflowTransitionError:
    before = workflow.current_state
    with pytest.raises(InvalidWorkflowTransitionError) as exc:
        machine(db).transition(db, workflow, target)
    assert workflow.current_state is before  # unchanged, in memory
    assert exc.value.current_state is before and exc.value.target_state is target
    return exc.value


# ----- entering REVIEW_RUNNING ---------------------------------------------------------------


def test_review_running_is_refused_when_there_is_no_ci_result(db, workflow, engineering_run):
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    error = refused(db, workflow, WorkflowState.REVIEW_RUNNING)

    assert "CI gate" in str(error) and "no CI result" in str(error)
    assert error.reason and error.workflow_id == workflow.workflow_id
    (event,) = rejections(db, workflow)
    assert event.event_type is AuditEventType.FAILURE
    meta = event.event_metadata
    assert (meta["from_state"], meta["to_state"]) == ("CI_RUNNING", "REVIEW_RUNNING")
    assert meta["decision"]["outcome"] == "blocked_non_correctable"
    assert meta["decision"]["blocking"][0]["code"] == "CI_RESULT_MISSING"


def test_the_refusal_leaves_the_stored_state_unchanged_and_the_event_survives_a_rollback(
    db, workflow, engineering_run
):
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    db.commit()
    refused(db, workflow, WorkflowState.REVIEW_RUNNING)
    db.rollback()  # the caller gives up; the record of the attempt stays

    db.expire_all()
    assert db.get(Workflow, workflow.workflow_id).current_state is WorkflowState.CI_RUNNING
    assert len(rejections(db, workflow)) == 1


def test_review_running_is_refused_when_a_required_check_failed(db, workflow, engineering_run):
    record_ci(db, workflow, engineering_run, 1, outcomes={"npm test": FAILED})
    set_state(db, workflow, WorkflowState.CI_RUNNING)

    error = refused(db, workflow, WorkflowState.REVIEW_RUNNING)

    assert "blocked_correctable" in str(error) and "test" in str(error)
    (event,) = rejections(db, workflow)
    assert event.event_metadata["decision"]["blocking"][0]["check"] == "test"
    assert event.event_metadata["decision"]["ci_result_artefact_id"]


def test_review_running_is_refused_when_a_required_check_was_skipped(db, workflow, engineering_run):
    record_ci(
        db,
        workflow,
        engineering_run,
        1,
        "install: npm ci | , stop_on_failure: true",
        "test: npm test",
        outcomes={"npm ci": FAILED},
    )
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    refused(db, workflow, WorkflowState.REVIEW_RUNNING)
    (event,) = rejections(db, workflow)
    codes = [b["code"] for b in event.event_metadata["decision"]["blocking"]]
    assert "REQUIRED_CHECK_SKIPPED" in codes


def test_review_running_is_refused_after_an_infrastructure_error(db, workflow, engineering_run):
    record_ci(db, workflow, engineering_run, 1, outcomes={"npm run lint": docker_failure("down")})
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    refused(db, workflow, WorkflowState.REVIEW_RUNNING)
    (event,) = rejections(db, workflow)
    assert event.event_metadata["decision"]["failure_category"] == "DOCKER_FAILURE"


def test_review_running_is_allowed_when_the_gate_passes(db, workflow, engineering_run):
    recorded = record_ci(db, workflow, engineering_run, 1)
    set_state(db, workflow, WorkflowState.CI_RUNNING)

    machine(db).transition(db, workflow, WorkflowState.REVIEW_RUNNING)

    assert workflow.current_state is WorkflowState.REVIEW_RUNNING
    assert rejections(db, workflow) == []
    kinds = [e.event_type for e in AuditService(db).list_for_workflow(workflow.workflow_id)]
    assert kinds[-1] is AuditEventType.STATE_TRANSITIONED
    assert recorded.run.passed


def test_an_optional_failure_does_not_stop_review(db, workflow, engineering_run):
    record_ci(
        db,
        workflow,
        engineering_run,
        1,
        "lint: npm run lint | , required: false",
        "test: npm test",
        outcomes={"npm run lint": FAILED},
    )
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    machine(db).transition(db, workflow, WorkflowState.REVIEW_RUNNING)
    assert workflow.current_state is WorkflowState.REVIEW_RUNNING


# ----- entering REVIEW_PASSED ----------------------------------------------------------------


def passed_review(db, workflow: Workflow) -> None:
    ArtefactService(db).create(
        workflow.workflow_id,
        ArtefactType.REVIEW_REPORT,
        {"review_id": "REV-001", "decision": "passed", "summary": "Looks good to me."},
        produced_by="reviewer",
    )


def test_review_passed_is_refused_when_the_review_says_passed_but_ci_failed(
    db, workflow, engineering_run
):
    record_ci(db, workflow, engineering_run, 1, outcomes={"npm test": FAILED})
    passed_review(db, workflow)  # whatever the review artefact says
    set_state(db, workflow, WorkflowState.REVIEW_RUNNING)

    error = refused(db, workflow, WorkflowState.REVIEW_PASSED)

    assert "CI gate" in str(error)
    (event,) = rejections(db, workflow)
    assert event.event_metadata["to_state"] == "REVIEW_PASSED"


def test_review_passed_is_refused_without_a_ci_result(db, workflow, engineering_run):
    passed_review(db, workflow)
    set_state(db, workflow, WorkflowState.REVIEW_RUNNING)
    refused(db, workflow, WorkflowState.REVIEW_PASSED)


def test_review_passed_is_allowed_when_the_gate_passes(db, workflow, engineering_run):
    record_ci(db, workflow, engineering_run, 1)
    passed_review(db, workflow)
    set_state(db, workflow, WorkflowState.REVIEW_RUNNING)

    machine(db).transition(db, workflow, WorkflowState.REVIEW_PASSED)

    assert workflow.current_state is WorkflowState.REVIEW_PASSED
    assert rejections(db, workflow) == []


def test_a_later_failing_rerun_of_the_same_iteration_overrides_an_earlier_pass(
    db, workflow, engineering_run
):
    record_ci(db, workflow, engineering_run, 1)  # passed
    record_ci(db, workflow, engineering_run, 1, outcomes={"npm test": FAILED})  # re-run: failed
    passed_review(db, workflow)
    set_state(db, workflow, WorkflowState.REVIEW_RUNNING)
    refused(db, workflow, WorkflowState.REVIEW_PASSED)


def test_a_failing_ci_result_discovered_during_review_stops_review_passed(
    db, workflow, engineering_run
):
    record_ci(db, workflow, engineering_run, 1)
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    machine(db).transition(db, workflow, WorkflowState.REVIEW_RUNNING)

    record_ci(db, workflow, engineering_run, 1, outcomes={"npm run lint": FAILED})
    passed_review(db, workflow)
    refused(db, workflow, WorkflowState.REVIEW_PASSED)
    assert workflow.current_state is WorkflowState.REVIEW_RUNNING


# ----- the current iteration ----------------------------------------------------------------


def test_the_current_iteration_is_the_latest_engineering_run_not_a_counter(
    db, workflow, engineering_run_iteration
):
    first = engineering_run_iteration(1)
    record_ci(db, workflow, first, 1)  # iteration 1 passed
    engineering_run_iteration(2)  # a correction iteration produced new code; no CI for it yet
    set_state(db, workflow, WorkflowState.CI_RUNNING)

    error = refused(db, workflow, WorkflowState.REVIEW_RUNNING)

    assert "iteration 1, not 2" in str(error)  # the old pass is for old code


def test_a_result_for_the_current_iteration_is_what_counts(db, workflow, engineering_run_iteration):
    first = engineering_run_iteration(1)
    record_ci(db, workflow, first, 1, outcomes={"npm test": FAILED})
    second = engineering_run_iteration(2)
    record_ci(db, workflow, second, 2)  # iteration 2 passes
    set_state(db, workflow, WorkflowState.CI_RUNNING)

    machine(db).transition(db, workflow, WorkflowState.REVIEW_RUNNING)
    assert workflow.current_state is WorkflowState.REVIEW_RUNNING


def test_a_result_that_judged_an_older_version_of_the_engineering_run_is_stale(
    db, workflow, engineering_run
):
    record_ci(db, workflow, engineering_run, 1)
    ArtefactService(db).create_version(
        engineering_run.artefact_id, {"iteration": 1}, produced_by="engineering_run"
    )  # the run was resumed after CI looked at it
    set_state(db, workflow, WorkflowState.CI_RUNNING)

    error = refused(db, workflow, WorkflowState.REVIEW_RUNNING)
    assert "different engineering run" in str(error)


def test_a_workflow_with_no_engineering_run_cannot_enter_review(db, workflow):
    set_state(db, workflow, WorkflowState.CI_RUNNING)
    error = refused(db, workflow, WorkflowState.REVIEW_RUNNING)
    assert "no engineering run" in str(error)


# ----- the reusable check (the Draft MR step calls this) ---------------------------------------------


def test_assert_ci_gate_passed_returns_the_decision_when_it_passes(db, workflow, engineering_run):
    recorded = record_ci(db, workflow, engineering_run, 1)
    decision = assert_ci_gate_passed(db, workflow.workflow_id)

    assert decision.outcome is GateOutcome.PASSED
    assert decision.ci_result_artefact_id == str(recorded.ci_result.artefact_id)
    assert decision.iteration == 1 and decision.ci_result_version == 1
    assert assert_ci_gate_passed(db, workflow.workflow_id, iteration=1).passed


def test_assert_ci_gate_passed_raises_with_the_decision_when_it_does_not(
    db, workflow, engineering_run
):
    record_ci(db, workflow, engineering_run, 1, outcomes={"npm test": FAILED})
    with pytest.raises(CiGateNotPassedError) as exc:
        assert_ci_gate_passed(db, workflow.workflow_id)

    assert exc.value.decision.outcome is GateOutcome.BLOCKED_CORRECTABLE
    assert exc.value.workflow_id == workflow.workflow_id
    assert "blocked_correctable" in str(exc.value)


def test_assert_ci_gate_passed_for_an_iteration_with_no_engineering_run_raises(
    db, workflow, engineering_run
):
    record_ci(db, workflow, engineering_run, 1)
    with pytest.raises(CiGateNotPassedError):
        assert_ci_gate_passed(db, workflow.workflow_id, iteration=2)


# ----- what is not gated ----------------------------------------------------------------------


def test_only_the_two_review_states_are_gated():
    assert CI_GATED_STATES == {WorkflowState.REVIEW_RUNNING, WorkflowState.REVIEW_PASSED}


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (WorkflowState.CI_RUNNING, WorkflowState.CHANGES_REQUIRED),
        (WorkflowState.CI_RUNNING, WorkflowState.FAILED),
        (WorkflowState.CI_RUNNING, WorkflowState.CANCELLED),
        (WorkflowState.REVIEW_RUNNING, WorkflowState.CHANGES_REQUIRED),
        (WorkflowState.REVIEW_RUNNING, WorkflowState.FAILED),
    ],
)
def test_other_transitions_do_not_need_the_gate(db, workflow, engineering_run, start, target):
    set_state(db, workflow, start)  # no CI result exists at all
    machine(db).transition(db, workflow, target)
    assert workflow.current_state is target


def test_the_table_still_rejects_what_it_always_rejected(db, workflow, engineering_run):
    record_ci(db, workflow, engineering_run, 1)
    set_state(db, workflow, WorkflowState.ENGINEERING_RUNNING)
    with pytest.raises(InvalidWorkflowTransitionError):
        machine(db).transition(db, workflow, WorkflowState.REVIEW_RUNNING)
    assert rejections(db, workflow) == []  # refused by the table, before the gate was asked


def test_current_engineering_run_picks_the_highest_iteration(
    db, workflow, engineering_run_iteration
):
    artefacts = ArtefactService(db)
    assert current_engineering_run(artefacts, workflow.workflow_id) is None
    engineering_run_iteration(2)
    one = engineering_run_iteration(1)
    assert current_engineering_run(artefacts, workflow.workflow_id).content["iteration"] == 2
    assert (
        current_engineering_run(artefacts, workflow.workflow_id, 1).artefact_id == one.artefact_id
    )


def test_the_gate_policy_comes_from_the_policy_files(tmp_path):
    from pathlib import Path

    from gtaf_factory.orchestrator.ci import gate_policy_from_engine
    from gtaf_factory.policy_engine import PolicyEngine
    from tests.policy_support import TEST_WORKSPACE_ROOT, mutated_engine

    shipped = PolicyEngine.from_directory(
        Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies",
        workspace_root=TEST_WORKSPACE_ROOT,
    )
    assert gate_policy_from_engine(shipped).required_timeout_correctable is True

    def strict(trees):
        trees["retry_policy.yaml"]["ci_gate"] = {"required_timeout": "non_correctable"}

    assert gate_policy_from_engine(
        mutated_engine(tmp_path, strict)
    ).required_timeout_correctable is (False)
