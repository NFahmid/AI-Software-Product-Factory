"""The CI gate: pure decisions from a stored CI result, failing closed."""

from __future__ import annotations

import copy
import uuid
from typing import Any

import pytest

from gtaf_factory.sandbox.errors import docker_failure, policy_violation
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.schemas.ci_result import CiResultArtefact
from gtaf_factory.validation_engine import GateOutcome, GatePolicy, evaluate_ci_gate
from gtaf_factory.validation_engine.gate import BlockCode
from tests.validation_engine.support import ci_content, run_of, sandbox_result

FOUR = ("install: npm ci", "lint: npm run lint", "test: npm test", "build: npm run build")
FAILED = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="boom")
TIMED_OUT = sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137)
ARTEFACT_ID = str(uuid.uuid4())


def gate(content: Any, iteration: int | None = 1, **kwargs: Any):
    return evaluate_ci_gate(
        content, expected_iteration=iteration, artefact_id=ARTEFACT_ID, artefact_version=3, **kwargs
    )


def content_for(*checks: str, outcomes: dict | None = None, iteration: int = 1, **kw: Any):
    return ci_content(run_of(*checks, outcomes=outcomes, **kw), iteration=iteration)


def codes(decision) -> list[str]:
    return [b.code.value for b in decision.blocking]


# ----- passing ------------------------------------------------------------------------------


def test_all_required_checks_pass():
    decision = gate(content_for(*FOUR))

    assert decision.outcome is GateOutcome.PASSED and decision.passed
    assert not decision.correctable
    assert decision.blocking == () and decision.warnings == ()
    assert decision.failure_category is None
    assert decision.ci_result_artefact_id == ARTEFACT_ID and decision.ci_result_version == 3
    assert decision.iteration == 1
    assert "4 required checks passed" in decision.reason


def test_an_optional_failure_passes_with_a_warning():
    content = content_for(
        "lint: npm run lint | , required: false",
        "test: npm test",
        outcomes={"npm run lint": FAILED},
    )
    decision = gate(content)

    assert decision.passed
    (warning,) = decision.warnings
    assert (warning.check, warning.status.value) == ("lint", "failed")
    assert warning.failure_category == "LINT_FAILURE"
    assert warning.reason == "'lint' failed with exit code 1"


def test_an_optional_timeout_passes_with_a_warning():
    content = content_for(
        "lint: npm run lint | , required: false",
        "test: npm test",
        outcomes={"npm run lint": TIMED_OUT},
    )
    decision = gate(content)
    assert decision.passed and decision.warnings[0].status.value == "timed_out"
    assert decision.warnings[0].failure_category == "TIMEOUT"


# ----- correctable blocks -------------------------------------------------------------------


def test_a_failed_required_check_is_blocked_and_correctable():
    for name, category in [
        ("install", "INSTALL_FAILURE"),
        ("lint", "LINT_FAILURE"),
        ("test", "TEST_FAILURE"),
        ("build", "BUILD_FAILURE"),
    ]:
        command = f"npm run {name}"
        content = content_for(
            f"{name}: {command}", "other: npm run other", outcomes={command: FAILED}
        )
        decision = gate(content)

        assert decision.outcome is GateOutcome.BLOCKED_CORRECTABLE and decision.correctable
        (blocker,) = decision.blocking
        assert (blocker.code, blocker.check, blocker.correctable) == (
            BlockCode.REQUIRED_CHECK_FAILED,
            name,
            True,
        )
        assert blocker.failure_category == category == decision.failure_category
        assert blocker.reason == f"'{name}' failed with exit code 1"
        assert decision.ci_result_artefact_id == ARTEFACT_ID


def test_the_blockers_are_all_listed():
    content = content_for(*FOUR, outcomes={"npm test": FAILED, "npm run build": FAILED})
    decision = gate(content)
    assert [b.check for b in decision.blocking] == ["test", "build"]
    assert decision.correctable and decision.failure_category == "TEST_FAILURE"


def test_a_required_check_killed_for_memory_is_correctable():
    oom = sandbox_result(SandboxStatus.OOM_KILLED, exit_code=137)
    decision = gate(content_for("test: npm test", outcomes={"npm test": oom}))
    assert decision.correctable and decision.failure_category == "RESOURCE_LIMIT"


def test_a_skipped_required_check_blocks_and_is_never_a_pass():
    content = content_for(
        "install: npm ci | , stop_on_failure: true",
        "lint: npm run lint",
        "test: npm test",
        outcomes={"npm ci": FAILED},
    )
    decision = gate(content)

    assert decision.outcome is GateOutcome.BLOCKED_CORRECTABLE
    assert [(b.check, b.code.value) for b in decision.blocking] == [
        ("install", "REQUIRED_CHECK_FAILED"),
        ("lint", "REQUIRED_CHECK_SKIPPED"),
        ("test", "REQUIRED_CHECK_SKIPPED"),
    ]
    skipped = decision.blocking[1]
    assert skipped.status.value == "skipped" and skipped.correctable
    assert "did not run" in skipped.reason and "stop_on_failure" in skipped.reason


def test_a_skip_caused_by_an_infrastructure_error_is_not_correctable():
    content = content_for(
        "install: npm ci", "test: npm test", outcomes={"npm ci": docker_failure("down")}
    )
    decision = gate(content)
    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert [b.correctable for b in decision.blocking] == [False, False]


def test_a_skip_with_no_cause_is_not_correctable():
    content = content_for("lint: npm run lint", "test: npm test")
    content["checks"][1].update(
        status="skipped",
        exit_code=None,
        started_at=None,
        ended_at=None,
        failure_reason="skipped for no stated reason",
    )
    content["counts"].update(passed=1, skipped=1)
    content["status"] = "failed"
    content["failed_required_checks"] = ["test"]
    decision = gate(content)

    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["REQUIRED_CHECK_SKIPPED"]


def test_an_optional_skipped_check_is_only_a_warning():
    content = content_for(
        "install: npm ci | , stop_on_failure: true",
        "lint: npm run lint | , required: false",
        outcomes={"npm ci": FAILED},
    )
    decision = gate(content)
    assert decision.correctable and [b.check for b in decision.blocking] == ["install"]
    assert [w.check for w in decision.warnings] == ["lint"]


# ----- required timeouts: configurable ------------------------------------------------------


def test_a_required_timeout_is_correctable_by_default():
    content = content_for("test: npm test", outcomes={"npm test": TIMED_OUT})
    decision = gate(content)

    assert decision.outcome is GateOutcome.BLOCKED_CORRECTABLE
    assert codes(decision) == ["REQUIRED_CHECK_TIMED_OUT"]
    assert decision.failure_category == "TIMEOUT"


def test_a_required_timeout_can_be_configured_as_non_correctable():
    content = content_for("test: npm test", outcomes={"npm test": TIMED_OUT})
    decision = gate(content, policy=GatePolicy(required_timeout_correctable=False))

    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert decision.blocking[0].correctable is False
    assert decision.failure_category == "TIMEOUT"


def test_the_timeout_setting_only_affects_timeouts():
    strict = GatePolicy(required_timeout_correctable=False)
    content = content_for("test: npm test", outcomes={"npm test": FAILED})
    assert gate(content, policy=strict).outcome is GateOutcome.BLOCKED_CORRECTABLE
    assert gate(content_for("test: npm test"), policy=strict).passed


# ----- non-correctable blocks ---------------------------------------------------------------


def test_a_sandbox_error_is_blocked_and_not_correctable_with_its_category():
    content = content_for("test: npm test", outcomes={"npm test": docker_failure("no daemon")})
    decision = gate(content)

    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["SANDBOX_ERROR"]
    assert decision.failure_category == "DOCKER_FAILURE"
    assert "no daemon" in decision.blocking[0].reason


def test_a_policy_rejection_is_blocked_and_not_correctable_with_its_category():
    refusal = policy_violation("executable 'curl' is denied", rule_id="command.denied_executable")
    content = content_for("fetch: curl http://x", outcomes={"curl http://x": refusal})
    decision = gate(content)

    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["POLICY_REJECTED"]
    assert decision.failure_category == "POLICY_VIOLATION"
    assert "command.denied_executable" in decision.blocking[0].reason


def test_infrastructure_outranks_a_correctable_failure():
    content = content_for(
        "lint: npm run lint",
        "test: npm test",
        outcomes={"npm run lint": FAILED, "npm test": docker_failure("down")},
    )
    decision = gate(content)
    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert decision.failure_category == "DOCKER_FAILURE"
    assert {b.check for b in decision.blocking} == {"lint", "test"}


@pytest.mark.parametrize(
    "outcome",
    [docker_failure("down"), policy_violation("denied", rule_id="command.not_allowed")],
)
def test_an_optional_check_that_could_not_run_still_blocks(outcome):
    content = content_for(
        "lint: npm run lint | , required: false",
        "test: npm test",
        outcomes={"npm run lint": outcome},
    )
    decision = gate(content)
    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert decision.blocking[0].check == "lint"  # (a sandbox error also skips what follows)


def test_a_result_that_requires_nothing_does_not_pass():
    content = content_for("lint: npm run lint | , required: false")
    decision = gate(content)
    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["NO_REQUIRED_CHECKS"]


# ----- fail closed --------------------------------------------------------------------------


def test_a_missing_result_blocks():
    decision = gate(None)
    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["CI_RESULT_MISSING"]
    assert decision.failure_category == "CI_RESULT_MISSING"
    assert decision.iteration == 1 and not decision.passed


def test_no_iteration_to_gate_blocks_even_with_a_passing_result():
    decision = gate(content_for(*FOUR), iteration=None)
    assert codes(decision) == ["CI_RESULT_MISSING"] and not decision.passed


def test_a_result_for_another_iteration_blocks_even_if_it_passed():
    decision = gate(content_for(*FOUR, iteration=1), iteration=2)

    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["CI_RESULT_STALE"]
    assert "iteration 1, not 2" in decision.reason


def test_a_result_that_judged_another_engineering_run_blocks():
    content = content_for(*FOUR)
    run_id = content["source_engineering_run_id"]

    assert gate(content, expected_engineering_run=(run_id, 1)).passed
    for expected in ((str(uuid.uuid4()), 1), (run_id, 2)):
        decision = gate(content, expected_engineering_run=expected)
        assert codes(decision) == ["CI_RESULT_STALE"] and not decision.passed


@pytest.mark.parametrize(
    "damage",
    [
        lambda c: c.pop("checks"),
        lambda c: c.update(status="great"),
        lambda c: c.update(unexpected=1),
        lambda c: c["checks"][0].update(status="success"),
        lambda c: c["counts"].update(passed=99),
        lambda c: c.update(failed_required_checks=["ghost"]),
        lambda c: c.update(iteration="one"),
        lambda c: c.clear(),
    ],
)
def test_a_malformed_result_blocks(damage):
    content = copy.deepcopy(content_for(*FOUR))
    damage(content)
    decision = gate(content)

    assert decision.outcome is GateOutcome.BLOCKED_NON_CORRECTABLE
    assert codes(decision) == ["CI_RESULT_INVALID"]
    assert "does not match its schema" in decision.reason


def test_a_result_that_lies_about_a_pass_is_caught_by_its_own_checks():
    content = content_for(*FOUR, outcomes={"npm test": FAILED})
    content["status"] = "passed"  # but a required check failed
    content["failed_required_checks"] = []
    content["counts"].update(passed=4, failed=0)
    assert codes(gate(content)) == ["CI_RESULT_INVALID"]


def test_non_mapping_input_blocks():
    for junk in ["passed", 42, [], True]:
        assert not gate(junk).passed


def test_the_gate_accepts_a_parsed_result_too():
    parsed = CiResultArtefact.model_validate(content_for(*FOUR))
    assert gate(parsed).passed


# ----- the decision itself ------------------------------------------------------------------


def test_the_decision_is_json_ready_for_the_audit_trail():
    import json

    decision = gate(
        content_for(
            "lint: npm run lint | , required: false",
            "test: npm test",
            outcomes={"npm run lint": FAILED, "npm test": FAILED},
        )
    )
    dumped = json.loads(json.dumps(decision.to_dict()))

    assert dumped["outcome"] == "blocked_correctable" and dumped["iteration"] == 1
    assert dumped["ci_result_artefact_id"] == ARTEFACT_ID
    assert dumped["blocking"][0]["check"] == "test"
    assert dumped["blocking"][0]["failure_category"] == "TEST_FAILURE"
    assert dumped["warnings"][0]["check"] == "lint"


def test_the_gate_is_deterministic():
    content = content_for(*FOUR, outcomes={"npm test": FAILED})
    assert gate(content) == gate(copy.deepcopy(content))


def test_the_gate_module_imports_nothing_it_must_not():
    import ast
    from pathlib import Path

    import gtaf_factory.validation_engine.gate as module

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    imported = {
        (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [None])
    }
    forbidden = ("orchestrator", "sqlalchemy", "database", "sandbox", "langgraph", "httpx")
    assert not {m for m in imported if m.removeprefix("gtaf_factory.").split(".")[0] in forbidden}
