"""Guards around the failure handling: test-only fault injection stays test-only, the state
machine gained one narrow operation (not a looser transition table), and the retry policy for the
engineering step parses, applies and rejects what it must."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from gtaf_factory.agents.engineer.factory import (
    SUPPORTED_HARNESSES,
    UnsupportedCodingHarnessError,
    get_harness,
)
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions, EngineeringSettings
from gtaf_factory.orchestrator.state_machine import (
    ALLOWED_TRANSITIONS,
    RESTORABLE_FROM_FAILED,
    InvalidWorkflowTransitionError,
    WorkflowStateMachine,
)
from gtaf_factory.policy_engine.models import RetryCategory, RetryPolicy
from tests.policy_support import make_engine

ROOT = Path(__file__).resolve().parents[1]
SHIPPED_POLICY = ROOT / "gtaf_factory" / "policies" / "retry_policy.yaml"
SHIPPED_PACKAGES = (
    "agents",
    "api",
    "database",
    "engineering",
    "evals",
    "factory_common",
    "integrations",
    "orchestrator",
    "policy_engine",
    "prompts",
    "sandbox",
    "schemas",
)


# ----- fault injection can never be switched on in production


def test_fault_injection_cannot_be_built_outside_a_pytest_session() -> None:
    code = "from tests.engineering.fault_injection import FaultInjector\nFaultInjector()\n"
    done = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert done.returncode != 0
    assert "only available inside a pytest session" in done.stderr


def test_no_shipped_module_imports_the_fault_injection_facility() -> None:
    offenders = []
    for package in SHIPPED_PACKAGES:
        for path in (ROOT / "gtaf_factory" / package).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                modules = []
                if isinstance(node, ast.Import):
                    modules = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                if any(m.startswith("tests.engineering") for m in modules):
                    offenders.append(path.relative_to(ROOT).as_posix())
    assert not offenders, f"shipped code must not import the fault injector: {offenders}"


def test_no_setting_or_environment_variable_can_enable_fault_injection() -> None:
    risky = re.compile(r"(^|_)(fault|inject)", re.IGNORECASE)  # whole words: not "default"
    for settings_class in (Settings, EngineeringSettings, EngineeringRunOptions):
        assert not [n for n in settings_class.model_fields if risky.search(n)], settings_class
    names = re.findall(
        r"^#?\s*([A-Z][A-Z0-9_]*)=",
        (ROOT / "gtaf_factory" / "resources" / "env.example").read_text(),
        re.M,
    )
    assert names and not [n for n in names if risky.search(n)]


def test_the_harness_factory_never_returns_a_fault_injecting_harness():
    for name in ["fault", "fault-injecting", "fault_injecting", "inject", "faulty"]:
        assert not [h for h in SUPPORTED_HARNESSES if "fault" in h or "inject" in h]
        settings = Settings(_env_file=None, coding_harness=name)  # type: ignore[call-arg]
        with pytest.raises(UnsupportedCodingHarnessError):
            get_harness(settings)


# ----- the state machine: one narrow, audited operation


class Row:
    """A workflow stand-in: the machine only needs ``current_state`` and an id."""

    def __init__(self, state: WorkflowState) -> None:
        self.current_state = state
        self.workflow_id = uuid.uuid4()


class FakeDb:
    def add(self, _: Any) -> None: ...
    def flush(self) -> None: ...


def test_the_transition_table_is_unchanged_and_failed_is_still_terminal() -> None:
    assert ALLOWED_TRANSITIONS[WorkflowState.FAILED] == frozenset()
    machine = WorkflowStateMachine()
    for target in RESTORABLE_FROM_FAILED:
        assert not machine.can_transition(WorkflowState.FAILED, target)
        with pytest.raises(InvalidWorkflowTransitionError):
            machine.transition(FakeDb(), Row(WorkflowState.FAILED), target)  # type: ignore[arg-type]
    # ENGINEERING_RUNNING still cannot go back to READY_FOR_IMPLEMENTATION either
    assert not machine.can_transition(
        WorkflowState.ENGINEERING_RUNNING, WorkflowState.READY_FOR_IMPLEMENTATION
    )


@pytest.mark.parametrize("target", sorted(RESTORABLE_FROM_FAILED, key=str))
def test_a_failed_workflow_can_be_restored_to_an_engineering_state_and_it_is_audited(
    target: WorkflowState,
) -> None:
    seen: list[tuple[WorkflowState, WorkflowState]] = []
    machine = WorkflowStateMachine([lambda wf, a, b: seen.append((a, b))])
    row = Row(WorkflowState.FAILED)
    machine.restore_from_failed(FakeDb(), row, target)  # type: ignore[arg-type]
    assert row.current_state is target
    assert seen == [(WorkflowState.FAILED, target)]


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (WorkflowState.FAILED, WorkflowState.NEW),
        (WorkflowState.FAILED, WorkflowState.ENGINEERING_RUNNING),
        (WorkflowState.FAILED, WorkflowState.CI_RUNNING),
        (WorkflowState.FAILED, WorkflowState.APPROVED_FOR_DESIGN),
        (WorkflowState.ENGINEERING_RUNNING, WorkflowState.READY_FOR_IMPLEMENTATION),
        (WorkflowState.CANCELLED, WorkflowState.READY_FOR_IMPLEMENTATION),
        (WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.CHANGES_REQUIRED),
        (WorkflowState.READY_FOR_IMPLEMENTATION, WorkflowState.CHANGES_REQUIRED),
    ],
)
def test_nothing_else_can_be_restored(current: WorkflowState, target: WorkflowState) -> None:
    seen: list[Any] = []
    machine = WorkflowStateMachine([lambda *a: seen.append(a)])
    row = Row(current)
    with pytest.raises(InvalidWorkflowTransitionError):
        machine.restore_from_failed(FakeDb(), row, target)  # type: ignore[arg-type]
    assert row.current_state is current and seen == []  # untouched, nobody notified


# ----- the retry policy of the engineering step


def shipped() -> dict[str, Any]:
    return yaml.safe_load(SHIPPED_POLICY.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_the_shipped_policy_has_the_documented_engineering_defaults() -> None:
    engine = make_engine()  # loads a copy of the shipped retry policy
    limits = engine.engineering_retry()
    assert (limits.global_max_retries, limits.max_resumes) == (6, 10)
    attempts = {
        ("RATE_LIMITED", "harness"): 3,  # rate limits and provider errors: up to 3 attempts
        ("LLM_API_ERROR", "harness"): 3,
        ("TIMEOUT", "harness"): 2,  # a timed-out harness: one retry
        ("DOCKER_UNAVAILABLE", None): 2,
        ("DOCKER_FAILURE", None): 2,
        ("NETWORK_ERROR", "clone"): 3,  # temporary GitLab errors
        ("RATE_LIMITED", "clone"): 5,  # GitLab's own rate limit keeps the general number
        ("INVALID_RESULT", "harness"): 2,
        ("NO_CHANGES", "harness"): 1,  # never: the same task gives the same empty result
        ("GIT_CONFLICT", "push"): 1,  # a rejected push is never retried
        ("GITLAB_AUTH_FAILURE", "push"): 1,
        ("POLICY_VIOLATION", None): 1,
    }
    for (category, step), expected in attempts.items():
        assert engine.retry_for(category, step).max_attempts == expected, (category, step)


def test_the_shipped_file_and_the_test_copy_agree() -> None:
    copy = ROOT / "tests" / "fixtures" / "policies" / "valid" / "retry_policy.yaml"
    assert yaml.safe_load(copy.read_text(encoding="utf-8")) == shipped()


def test_an_older_policy_without_the_engineering_section_still_loads_with_defaults() -> None:
    data = shipped()
    del data["engineering"]
    policy = RetryPolicy.model_validate(data)
    assert (policy.engineering.global_max_retries, policy.engineering.max_resumes) == (6, 10)
    assert dict(policy.engineering.by_step) == {}


def test_every_policy_category_is_a_known_retry_category() -> None:
    known = {c.value for c in RetryCategory}
    assert set(shipped()["retries"]["by_category"]) <= known
    assert "INVALID_RESULT" in known


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["engineering"]["by_step"].update({"deploy": {"TIMEOUT": {"max_attempts": 2}}}),
        lambda d: d["engineering"]["by_step"].update(
            {"push": {"GIT_CONFLICT": {"max_attempts": 2}}}
        ),
        lambda d: d["engineering"]["by_step"].update(
            {"harness": {"NO_CHANGES": {"max_attempts": 3}}}
        ),
        lambda d: d["engineering"].update({"global_max_retries": 21}),
        lambda d: d["engineering"].update({"global_max_retries": -1}),
        lambda d: d["engineering"].update({"max_resumes": 11}),
        lambda d: d["engineering"].update({"force_push": True}),
        lambda d: d["retries"]["by_category"].update({"NO_CHANGES": {"max_attempts": 2}}),
    ],
    ids=[
        "unknown-step",
        "retry-a-conflict",
        "retry-no-changes",
        "global-cap-too-high",
        "negative-cap",
        "too-many-resumes",
        "unknown-key",
        "no-changes-in-categories",
    ],
)
def test_the_policy_rejects_unsafe_or_unknown_retry_settings(mutate: Any) -> None:
    data = shipped()
    mutate(data)
    with pytest.raises((ValidationError, ValueError)):
        RetryPolicy.model_validate(data)


def test_a_step_override_changes_only_that_step() -> None:
    data = shipped()
    data["engineering"]["by_step"] = {"push": {"NETWORK_ERROR": {"max_attempts": 2}}}
    policy = RetryPolicy.model_validate(data)
    assert policy.engineering.by_step["push"][RetryCategory.NETWORK_ERROR].max_attempts == 2
