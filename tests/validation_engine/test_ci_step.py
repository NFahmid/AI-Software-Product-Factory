"""The CI_RUNNING step against the real database and a mocked sandbox."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.database.models import Workflow, WorkflowState
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.ci.step import (
    CiStepError,
    CiStepService,
    StaticWorkspaceProvider,
    StepOutcome,
)
from gtaf_factory.sandbox.errors import docker_failure, policy_violation
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.validation_engine import GateOutcome, GatePolicy, ValidationConfigError
from tests.validation_engine.support import (
    FakeSandbox,
    make_config,
    record_ci,
    sandbox_result,
    set_state,
)

FAILED = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="2 tests failed")
TIMED_OUT = sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137)
CHECKS = ("install: npm ci", "lint: npm run lint", "test: npm test", "build: npm run build")


class Env:
    def __init__(self, db, workflow: Workflow, tmp_path: Path) -> None:
        self.db = db
        self.workflow = workflow
        self.workspace = tmp_path
        self.sandbox = FakeSandbox()
        self.config_requests: list[str] = []

    def service(self, **overrides: Any) -> CiStepService:
        def load(repository: str):
            self.config_requests.append(repository)
            return make_config(*CHECKS)

        options: dict[str, Any] = {
            "runner": self.sandbox,
            "workspaces": StaticWorkspaceProvider(self.workspace),
            "config_loader": load,
        }
        options.update(overrides)
        return CiStepService(self.db, **options)

    def events(self, *types: AuditEventType) -> list[AuditEvent]:
        found = AuditService(self.db).list_for_workflow(self.workflow.workflow_id)
        return [e for e in found if not types or e.event_type in types]


@pytest.fixture()
def env(db, workflow, tmp_path) -> Env:
    return Env(db, workflow, tmp_path)


@pytest.fixture()
def in_ci(env, engineering_run_iteration):
    """A workflow in CI_RUNNING whose engineering run (iteration 1) is ready to be validated."""
    run = engineering_run_iteration(1)
    set_state(env.db, env.workflow, WorkflowState.CI_RUNNING)
    return run


# ----- routing ------------------------------------------------------------------------------


def test_a_passing_run_goes_to_review(env, in_ci):
    result = env.service().run(env.workflow.workflow_id)

    assert result.decision.outcome is GateOutcome.PASSED
    assert (result.from_state, result.to_state) == (
        WorkflowState.CI_RUNNING,
        WorkflowState.REVIEW_RUNNING,
    )
    assert env.workflow.current_state is WorkflowState.REVIEW_RUNNING
    assert result.outcome is StepOutcome.ROUTED and result.ran_validation and result.error is None
    assert result.iteration == 1


def test_a_failing_test_goes_back_to_engineering_not_to_review(env, in_ci):
    env.sandbox.outcomes["npm test"] = FAILED
    result = env.service().run(env.workflow.workflow_id)

    assert result.decision.outcome is GateOutcome.BLOCKED_CORRECTABLE
    assert result.to_state is WorkflowState.CHANGES_REQUIRED
    assert env.workflow.current_state is WorkflowState.CHANGES_REQUIRED
    assert result.decision.failure_category == "TEST_FAILURE"


def test_an_infrastructure_failure_goes_to_failed_with_its_category(env, in_ci):
    env.sandbox.outcomes["npm ci"] = docker_failure("daemon is not running")
    result = env.service().run(env.workflow.workflow_id)

    assert result.decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert result.to_state is WorkflowState.FAILED
    assert env.workflow.current_state is WorkflowState.FAILED
    assert result.decision.failure_category == "DOCKER_FAILURE"
    (gate,) = env.events(AuditEventType.CI_GATE_EVALUATED)
    assert gate.event_metadata["failure_category"] == "DOCKER_FAILURE"


def test_a_policy_rejected_command_goes_to_failed_with_its_category(env, in_ci):
    refusal = policy_violation("executable 'npm' is denied", rule_id="command.denied_executable")
    env.sandbox.outcomes["npm run lint"] = refusal
    result = env.service().run(env.workflow.workflow_id)

    assert result.to_state is WorkflowState.FAILED
    assert result.decision.failure_category == "POLICY_VIOLATION"


@pytest.mark.parametrize(
    ("policy", "expected_outcome", "expected_state"),
    [
        (GatePolicy(), GateOutcome.BLOCKED_CORRECTABLE, WorkflowState.CHANGES_REQUIRED),
        (
            GatePolicy(required_timeout_correctable=False),
            GateOutcome.BLOCKED_NON_CORRECTABLE,
            WorkflowState.FAILED,
        ),
    ],
)
def test_a_required_timeout_is_routed_by_the_configured_policy(
    env, in_ci, policy, expected_outcome, expected_state
):
    env.sandbox.outcomes["npm test"] = TIMED_OUT
    result = env.service(gate_policy=policy).run(env.workflow.workflow_id)

    assert result.decision.outcome is expected_outcome
    assert env.workflow.current_state is expected_state
    assert result.decision.failure_category == "TIMEOUT"


def test_a_skipped_required_check_never_reaches_review(env, in_ci):
    def load(repository: str):
        return make_config("install: npm ci | , stop_on_failure: true", "test: npm test")

    env.sandbox.outcomes["npm ci"] = FAILED
    result = env.service(config_loader=load).run(env.workflow.workflow_id)

    assert result.to_state is WorkflowState.CHANGES_REQUIRED
    assert [b.code.value for b in result.decision.blocking] == [
        "REQUIRED_CHECK_FAILED",
        "REQUIRED_CHECK_SKIPPED",
    ]


def test_an_optional_failure_is_a_warning_and_the_run_proceeds(env, in_ci):
    def load(repository: str):
        return make_config("lint: npm run lint | , required: false", "test: npm test")

    env.sandbox.outcomes["npm run lint"] = FAILED
    result = env.service(config_loader=load).run(env.workflow.workflow_id)

    assert result.to_state is WorkflowState.REVIEW_RUNNING
    assert [w.check for w in result.decision.warnings] == ["lint"]
    (gate,) = env.events(AuditEventType.CI_GATE_EVALUATED)
    assert gate.event_metadata["warnings"][0]["check"] == "lint"


# ----- what the step hands to the validation entry point ----------------------------------------


def test_the_right_inputs_reach_validation(env, db, engineering_run_iteration):
    engineering_run_iteration(1)
    second = engineering_run_iteration(2, repository="group/other")
    set_state(db, env.workflow, WorkflowState.CI_RUNNING)
    result = env.service().run(env.workflow.workflow_id)

    assert env.config_requests == ["group/other"]  # the repository named by the run
    specs = env.sandbox.specs
    assert len(specs) == 4
    assert {s.workflow_id for s in specs} == {str(env.workflow.workflow_id)}
    assert {s.workspace_path for s in specs} == {env.workspace}
    stored = ArtefactService(db).get_latest_version(uuid.UUID(result.ci_result_artefact_id))
    assert stored.type is ArtefactType.CI_RESULT
    assert stored.content["iteration"] == 2
    assert stored.parent_ids == [str(second.artefact_id)]
    assert stored.content["source_engineering_run_id"] == str(second.artefact_id)
    assert stored.content["workflow_id"] == str(env.workflow.workflow_id)


def test_each_iteration_gets_its_own_version_of_the_ci_result(env, db, engineering_run_iteration):
    engineering_run_iteration(1)
    set_state(db, env.workflow, WorkflowState.CI_RUNNING)
    env.sandbox.outcomes["npm test"] = FAILED
    first = env.service().run(env.workflow.workflow_id)

    set_state(db, env.workflow, WorkflowState.CI_RUNNING)  # (the engineering step is not run here)
    engineering_run_iteration(2)
    env.sandbox.outcomes.clear()
    second = env.service().run(env.workflow.workflow_id)

    assert first.ci_result_artefact_id == second.ci_result_artefact_id  # one lineage
    assert (first.decision.ci_result_version, second.decision.ci_result_version) == (1, 2)
    assert second.to_state is WorkflowState.REVIEW_RUNNING


# ----- audit and checkpoints -------------------------------------------------------------------


def test_the_decision_and_the_transition_are_audited_with_the_ci_artefact_id(env, in_ci):
    env.sandbox.outcomes["npm test"] = FAILED
    result = env.service().run(env.workflow.workflow_id)

    kinds = [e.event_type for e in env.events()]
    assert kinds.index(AuditEventType.VALIDATION_COMPLETED) < kinds.index(
        AuditEventType.CI_GATE_EVALUATED
    )
    assert kinds.index(AuditEventType.CI_GATE_EVALUATED) < kinds.index(
        AuditEventType.STATE_TRANSITIONED
    )
    (gate,) = env.events(AuditEventType.CI_GATE_EVALUATED)
    assert gate.event_metadata["outcome"] == "blocked_correctable"
    assert gate.event_metadata["iteration"] == 1
    assert gate.event_metadata["ci_result_artefact_id"] == result.ci_result_artefact_id
    assert gate.event_metadata["blocking_checks"][0]["check"] == "test"
    assert gate.event_metadata["reused_existing_result"] is False
    (transition,) = env.events(AuditEventType.STATE_TRANSITIONED)
    meta = transition.event_metadata
    assert (meta["from_state"], meta["to_state"]) == ("CI_RUNNING", "CHANGES_REQUIRED")
    assert meta["ci_result_artefact_id"] == result.ci_result_artefact_id
    assert meta["iteration"] == 1 and meta["gate_outcome"] == "blocked_correctable"


def test_a_failure_keeps_the_last_valid_state(env, in_ci):
    checkpoints = CheckpointService(env.db)
    before = checkpoints.create(env.workflow.workflow_id, WorkflowState.CI_RUNNING)
    env.sandbox.outcomes["npm ci"] = docker_failure("daemon is not running")
    env.service().run(env.workflow.workflow_id)

    failed = [
        c
        for c in env.workflow.checkpoints
        if c.status is CheckpointStatus.FAILED and c.state is WorkflowState.FAILED
    ]
    (checkpoint,) = failed
    context = checkpoint.orchestrator_context
    assert context["last_valid_state"] == "CI_RUNNING" and context["step"] == "ci"
    assert context["failure_category"] == "DOCKER_FAILURE" and context["iteration"] == 1
    assert checkpoints.get_latest_valid(env.workflow.workflow_id).checkpoint_id == (
        before.checkpoint_id
    )  # the valid checkpoint was not touched


def test_a_valid_checkpoint_is_written_for_the_new_state(env, in_ci):
    result = env.service().run(env.workflow.workflow_id)
    latest = CheckpointService(env.db).get_latest_valid(env.workflow.workflow_id)
    assert latest.state is WorkflowState.REVIEW_RUNNING
    assert latest.artefact_refs == [result.ci_result_artefact_id]


# ----- re-entry ----------------------------------------------------------------------------------


def test_running_the_step_again_after_it_routed_starts_no_duplicate_run(env, in_ci):
    service = env.service()
    first = service.run(env.workflow.workflow_id)
    runs_before = len(env.sandbox.specs)
    events_before = len(env.events())

    again = service.run(env.workflow.workflow_id)

    assert again.outcome is StepOutcome.ALREADY_ROUTED and not again.ran_validation
    assert again.to_state is first.to_state is WorkflowState.REVIEW_RUNNING
    assert again.decision.ci_result_artefact_id == first.decision.ci_result_artefact_id
    assert len(env.sandbox.specs) == runs_before  # nothing was run again
    assert len(env.events()) == events_before  # and nothing was recorded again


def test_an_interrupted_step_reuses_the_stored_result_instead_of_running_again(env, in_ci):
    # the process died after the result was stored but before the workflow was routed
    record_ci(env.db, env.workflow, in_ci, 1, *CHECKS, outcomes={"npm test": FAILED})
    service = env.service(runner=FakeSandbox())
    result = service.run(env.workflow.workflow_id)

    assert not result.ran_validation and result.outcome is StepOutcome.ROUTED
    assert result.to_state is WorkflowState.CHANGES_REQUIRED
    assert env.sandbox.specs == []
    versions = ArtefactService(env.db).get_history(uuid.UUID(result.ci_result_artefact_id))
    assert [v.version for v in versions] == [1]  # still one version
    (gate,) = env.events(AuditEventType.CI_GATE_EVALUATED)
    assert gate.event_metadata["reused_existing_result"] is True


def test_a_result_for_an_older_engineering_run_is_not_reused(env, in_ci):
    record_ci(env.db, env.workflow, in_ci, 1, *CHECKS, outcomes={"npm test": FAILED})
    ArtefactService(env.db).create_version(
        in_ci.artefact_id, dict(in_ci.content), produced_by="engineering_run"
    )  # the run changed after CI looked at it
    result = env.service().run(env.workflow.workflow_id)

    assert result.ran_validation and result.to_state is WorkflowState.REVIEW_RUNNING


def test_a_step_that_never_ran_for_this_state_refuses(env, engineering_run_iteration):
    engineering_run_iteration(1)
    set_state(env.db, env.workflow, WorkflowState.READY_FOR_IMPLEMENTATION)
    with pytest.raises(CiStepError, match="needs a workflow in CI_RUNNING"):
        env.service().run(env.workflow.workflow_id)
    assert env.sandbox.specs == [] and env.workflow.current_state is (
        WorkflowState.READY_FOR_IMPLEMENTATION
    )


def test_an_unknown_workflow_is_refused(env):
    with pytest.raises(CiStepError, match="not found"):
        env.service().run(uuid.uuid4())


# ----- fail closed when no result can be produced ----------------------------------------------


def test_an_invalid_check_config_ends_in_failed_not_in_a_stuck_workflow(env, in_ci):
    def broken(repository: str):
        raise ValidationConfigError("no validation config for repository 'x'")

    result = env.service(config_loader=broken).run(env.workflow.workflow_id)

    assert result.to_state is WorkflowState.FAILED
    assert result.decision.failure_category == "CI_RESULT_MISSING"
    assert "no validation config" in (result.error or "")
    assert env.sandbox.specs == []
    (gate,) = env.events(AuditEventType.CI_GATE_EVALUATED)
    assert "no validation config" in gate.event_metadata["error"]


def test_a_crash_during_validation_ends_in_failed_and_is_audited(env, in_ci):
    class Crashing(FakeSandbox):
        def run(self, spec, *, context="validation"):  # type: ignore[no-untyped-def]
            raise RuntimeError("sandbox exploded")

    result = env.service(runner=Crashing()).run(env.workflow.workflow_id)

    assert result.to_state is WorkflowState.FAILED and not result.decision.passed
    assert "RuntimeError: sandbox exploded" in (result.error or "")
    failures = env.events(AuditEventType.FAILURE)
    assert any((e.event_metadata or {}).get("event") == "validation_crashed" for e in failures)


def test_a_workflow_without_an_engineering_run_ends_in_failed(env, db):
    set_state(db, env.workflow, WorkflowState.CI_RUNNING)
    result = env.service().run(env.workflow.workflow_id)

    assert result.to_state is WorkflowState.FAILED
    assert "no engineering run" in (result.error or "")
