"""PolicyEngine: actions, tools, credentials, approvals, retries, timeouts, audit, wiring."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import responses
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.api_client import GitLabApiClient
from gtaf_factory.integrations.gitlab.errors import (
    RETRYABLE_CATEGORIES,
    FailureCategory,
    GitLabIntegrationError,
)
from gtaf_factory.policy_engine import PolicyViolationError, run_selfcheck
from gtaf_factory.policy_engine.invariants import (
    ALLOWED_ACTIONS,
    FORBIDDEN_ACTIONS,
    KNOWN_TOOLS,
    NEVER_ALLOWED_TOOLS,
    NON_RETRYABLE_CATEGORIES,
)
from gtaf_factory.policy_engine.models import RetryCategory
from gtaf_factory.sandbox.errors import RETRYABLE_CATEGORIES as SANDBOX_RETRYABLE
from gtaf_factory.sandbox.errors import SandboxFailureCategory
from tests.policy_support import RecordingSink, make_engine, mutated_engine

ROOT = Path(__file__).resolve().parents[2]
SEC = "security_policy.yaml"
RET = "retry_policy.yaml"


def denied(fn, *a, **kw) -> PolicyViolationError:
    with pytest.raises(PolicyViolationError) as exc:
        fn(*a, **kw)
    return exc.value


# ----- actions ------------------------------------------------------------------------------


def test_forbidden_actions_always_denied(engine):
    for action in sorted(FORBIDDEN_ACTIONS):
        assert denied(engine.check_action, action, component="any").rule_id == "action.forbidden"


def test_unknown_actions_denied(engine):
    for action in ["", "merge", "push", "approve", "frobnicate", "DEPLOY"]:
        assert denied(engine.check_action, action, component="any").rule_id == "action.forbidden"


def test_allowed_actions(engine):
    for action in sorted(ALLOWED_ACTIONS):
        engine.check_action(action, component="gitlab_module")


def test_update_local_copy_is_allowed_and_never_a_remote_write(engine):
    """Local refs and fetches only: it passes, while every remote-changing action stays denied."""
    assert "update_local_copy" in ALLOWED_ACTIONS
    engine.check_action("update_local_copy", component="gitlab_module")
    for forbidden in ("delete_branch", "force_push", "push_protected_branch"):
        assert denied(engine.check_action, forbidden, component="gitlab_module")


# ----- branches -----------------------------------------------------------------------------


def test_branch_writable_rules(engine):
    for name, rule in [
        ("main", "branch.protected"),
        ("Master", "branch.protected"),
        ("refs/heads/main", "branch.protected"),
        ("develop", "branch.protected"),
        ("staging", "branch.protected"),
        ("release/1.0", "branch.protected"),
        ("hotfix/x", "branch.protected"),
        ("feature/x", "branch.prefix"),
        ("ai-factory/US-1-x", "branch.pattern"),
        ("ai-factory/../main", "branch.pattern"),
        ("ai-factory/US-001-x y", "branch.pattern"),
    ]:
        err = denied(engine.check_branch_writable, name, base_branch="trunk")
        assert err.rule_id == rule


def test_branch_base_and_caller_protected(engine):
    assert (
        denied(
            engine.check_branch_writable, "ai-factory/US-001-x", base_branch="ai-factory/US-001-x"
        ).rule_id
        == "branch.base"
    )
    assert (
        denied(
            engine.check_branch_writable,
            "ai-factory/US-001-x",
            base_branch="main",
            extra_protected=["ai-factory/*"],
        ).rule_id
        == "branch.protected"
    )
    engine.check_branch_writable("ai-factory/US-001-x", base_branch="main")


# ----- tools --------------------------------------------------------------------------------


def test_never_allowed_tools(engine):
    for tool in sorted(NEVER_ALLOWED_TOOLS):
        for agent in ["engineer", "reviewer", "product_manager", "designer", "x"]:
            assert denied(engine.check_tool, agent, tool).rule_id == "tool.never_allowed"


def test_unknown_agent_and_tool(engine):
    assert denied(engine.check_tool, "intern", "file_read").rule_id == "tool.unknown"
    assert denied(engine.check_tool, "engineer", "teleport").rule_id == "tool.unknown"


def test_non_engineers_have_no_tools(engine):
    for agent in ["reviewer", "product_manager", "designer"]:
        for tool in sorted(KNOWN_TOOLS):
            assert denied(engine.check_tool, agent, tool).rule_id == "tool.not_allowed"


def test_engineer_allowlist(engine):
    for tool in sorted(KNOWN_TOOLS):
        engine.check_tool("engineer", tool)  # every known tool is on the engineer's list


def test_harness_tool_policy(engine):
    hp = engine.harness_tool_policy()
    assert hp.allow_shell and hp.allow_file_edit and hp.shell_context == "agent_shell"
    assert hp.allow_network_tools is False


# ----- credentials --------------------------------------------------------------------------

TABLE = {
    "gitlab_module": {"GITLAB_READ_TOKEN", "GITLAB_WRITE_TOKEN", "GITLAB_MR_TOKEN"},
    "llm_client": {"OPENROUTER_API_KEY"},
    "database": {"DATABASE_URL"},
    "agents": set(),
    "sandbox_container": {"OPENROUTER_API_KEY"},
}
ALL_NAMES = sorted(set().union(*TABLE.values()))


def test_credential_table(engine):
    for component in sorted(TABLE):
        for name in ALL_NAMES:
            if name in TABLE[component]:
                engine.check_credential_access(component, name)
            else:
                assert denied(engine.check_credential_access, component, name).rule_id == (
                    "credential.not_allowed"
                )


def test_unknown_component(engine):
    assert denied(engine.check_credential_access, "ci", "X").rule_id == "credential.component"


def test_credential_names_for(engine):
    for component, names in TABLE.items():
        assert set(engine.credential_names_for(component)) == names


def test_factory_environment_rejects_production_names(engine):
    for name in [
        "PROD_DB_PASSWORD",
        "prod_token",
        "DEPLOY_KEY",
        "KUBECONFIG",
        "AWS_SECRET_ACCESS_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "TF_VAR_x",
        "CI_DEPLOY_USER",
        "HEROKU_API_KEY",
    ]:
        err = denied(engine.check_environment, {name: "canary"}, target="factory")
        assert err.rule_id == "credential.production_pattern" and name in err.details["names"]


def test_factory_environment_allows_factory_credentials(engine):
    engine.check_environment(
        {"GITLAB_READ_TOKEN": "x", "DATABASE_URL": "x", "OPENROUTER_API_KEY": "x", "PATH": "x"},
        target="factory",
    )


def test_sandbox_environment(engine):
    for name, rule in [
        ("GITLAB_WRITE_TOKEN", "credential.sandbox_denied"),
        ("DATABASE_URL", "credential.sandbox_denied"),
        ("AWS_SECRET_ACCESS_KEY", "credential.sandbox_denied"),
        ("KUBECONFIG", "credential.sandbox_denied"),
        ("PROD_DB_PASSWORD", "credential.sandbox_denied"),
        ("DEPLOY_TOKEN", "credential.production_pattern"),
        ("STRIPE_SECRET", "credential.not_allowed"),
        ("MY_API_TOKEN", "credential.not_allowed"),
    ]:
        assert denied(engine.check_environment, [name], target="sandbox").rule_id == rule


def test_sandbox_environment_allows_llm_key_and_plain_vars(engine):
    engine.check_environment(["OPENROUTER_API_KEY", "MY_FLAG", "PYTHONHASHSEED"], target="sandbox")


def test_credential_values_never_leak(audited_engine, policy_sink):
    canary = "canary-value-7f3a9c"
    with pytest.raises(PolicyViolationError) as exc:
        audited_engine.check_environment(
            {"GITLAB_WRITE_TOKEN": canary, "PROD_X": canary}, target="sandbox"
        )
    blob = (
        str(exc.value)
        + json.dumps(exc.value.details)
        + json.dumps([e.model_dump(mode="json") for e in policy_sink.events])
    )
    assert canary not in blob


# ----- approvals ----------------------------------------------------------------------------


def test_only_humans_decide(engine):
    for actor in ["agent", "system", "llm", "AGENT", None, "", "  "]:
        err = denied(
            engine.check_approval_decision,
            "product_approval",
            "approve",
            actor_type=actor,
            comment="ok",
        )
        assert err.rule_id == "approval.ai_actor"


@pytest.mark.parametrize("decision", ["approve", "cancel"])
def test_human_decisions_pass(engine, decision):
    engine.check_approval_decision("product_approval", decision, actor_type="human", comment=None)
    engine.check_approval_decision("product_approval", decision, actor_type="HUMAN", comment=None)


@pytest.mark.parametrize("decision", ["reject", "request_revision"])
def test_comment_required(engine, decision):
    err = denied(
        engine.check_approval_decision,
        "product_approval",
        decision,
        actor_type="human",
        comment="  ",
    )
    assert err.rule_id == "approval.comment_required"
    engine.check_approval_decision(
        "product_approval", decision, actor_type="human", comment="because"
    )


@pytest.mark.parametrize(
    ("gate", "decision"),
    [("product_approval", "merge"), ("product_approval", "deploy"), ("merge_gate", "approve")],
)
def test_invalid_decision_or_gate(engine, gate, decision):
    err = denied(engine.check_approval_decision, gate, decision, actor_type="human", comment="x")
    assert err.rule_id == "approval.decision"


# ----- retries / timeouts -------------------------------------------------------------------


def test_retry_for_retryable(engine):
    for category, attempts in [
        ("RATE_LIMITED", 5),
        ("TIMEOUT", 2),
        ("NETWORK_ERROR", 3),
        ("DOCKER_UNAVAILABLE", 2),
        ("DOCKER_FAILURE", 2),
        ("LLM_API_ERROR", 3),
    ]:
        spec = engine.retry_for(category)
        assert spec.max_attempts == attempts
        assert spec.backoff_max_seconds >= spec.backoff_base_seconds


def test_retry_spec_inherits_defaults(engine):
    timeout = engine.retry_for("TIMEOUT")
    assert (
        timeout.backoff_base_seconds,
        timeout.backoff_factor,
        timeout.backoff_max_seconds,
        timeout.jitter,
    ) == (1.0, 2.0, 30.0, True)
    assert engine.retry_for("RATE_LIMITED").honor_retry_after is True


def test_non_retryable_categories_get_one_attempt(engine):
    for category in sorted(NON_RETRYABLE_CATEGORIES):
        assert engine.retry_for(category).max_attempts == 1


def test_unlisted_category_is_not_retried(engine):
    assert engine.retry_for("SCHEMA_VALIDATION").max_attempts == 1
    assert engine.retry_for("SOMETHING_ELSE").max_attempts == 1


def test_backoff_delays(engine):
    spec = engine.retry_for("NETWORK_ERROR")
    assert [spec.delay(i, rng=1.0) for i in range(6)] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]
    assert 0.5 <= spec.delay(0, rng=0.0) <= 1.0


def test_timeout_for(engine):
    for component, seconds in [
        ("llm_call", 120),
        ("gitlab_api", 30),
        ("git_command", 300),
        ("docker_cli", 60),
        ("sandbox_agent", 1800),
        ("sandbox_validation", 600),
        ("ci_step", 600),
    ]:
        assert engine.timeout_for(component) == seconds


def test_timeout_for_unknown(engine):
    with pytest.raises(ValueError):
        engine.timeout_for("forever")


def test_loops(engine):
    assert engine.review_loop().max_engineering_iterations == 5
    assert engine.review_loop().on_exhaustion == "human_intervention_required"
    assert engine.schema_correction_attempts() == 4


def test_retry_categories_cover_code_categories():
    known = {c.value for c in RetryCategory}
    assert {c.value for c in FailureCategory} <= known
    assert {c.value for c in SandboxFailureCategory} <= known


def test_policy_retryability_never_contradicts_the_code(engine):
    """A category the code marks non-retryable is never retried; a retryable one has a spec."""
    code = {c.value: c in RETRYABLE_CATEGORIES for c in FailureCategory}
    code.update({c.value: c in SANDBOX_RETRYABLE for c in SandboxFailureCategory})
    for category, retryable in code.items():
        spec = engine.retry_for(category)
        if retryable:
            assert spec.max_attempts > 1, f"{category} is retryable in code but has no retry spec"
        else:
            assert spec.max_attempts == 1, f"{category} is non-retryable in code but retried"


# ----- YAML changes behaviour without code edits --------------------------------------------


def test_yaml_change_changes_timeout_allowlist_and_retry_count(tmp_path):
    def tune(trees: dict[str, Any]) -> None:
        trees[RET]["timeouts_seconds"]["gitlab_api"] = 45
        trees[RET]["retries"]["by_category"]["NETWORK_ERROR"]["max_attempts"] = 1
        trees[SEC]["commands"]["contexts"]["validation"]["allowed_executables"].append("make")

    base = make_engine()
    tuned = mutated_engine(tmp_path, tune)
    assert (base.timeout_for("gitlab_api"), tuned.timeout_for("gitlab_api")) == (30, 45)
    assert not base.evaluate_command(["make", "test"], context="validation").allowed
    assert tuned.evaluate_command(["make", "test"], context="validation").allowed

    def calls(engine) -> int:
        with responses.RequestsMock() as rsps:
            rsps.get("https://gitlab.example.com/api/v4/user", status=503, json={})
            client = GitLabApiClient(
                url="https://gitlab.example.com",
                token=SecretStr("glpat-x" * 3),
                role="read",
                timeout_seconds=engine.timeout_for("gitlab_api"),
                retry_for=engine.retry_for,
                sleep=lambda _s: None,
            )
            with pytest.raises(GitLabIntegrationError):
                client.get_current_user()
            return len(rsps.calls)

    assert (calls(base), calls(tuned)) == (3, 1)  # NETWORK_ERROR max_attempts 3 -> 1


# ----- audit --------------------------------------------------------------------------------

DENIALS = [
    (lambda e: e.check_action("merge_merge_request", component="x"), "action.forbidden"),
    (lambda e: e.check_branch_writable("main", base_branch=None), "branch.protected"),
    (lambda e: e.check_branch_name("feature/x"), "branch.prefix"),
    (lambda e: e.check_command(["curl", "x"], context="validation"), "command.denied_executable"),
    (lambda e: e.check_command(["git", "push"], context="agent_shell"), "command.git_subcommand"),
    (lambda e: e.check_tool("engineer", "docker"), "tool.never_allowed"),
    (lambda e: e.check_tool("reviewer", "shell"), "tool.not_allowed"),
    (lambda e: e.check_credential_access("agents", "OPENROUTER_API_KEY"), "credential.not_allowed"),
    (lambda e: e.check_credential_access("nobody", "X"), "credential.component"),
    (
        lambda e: e.check_environment({"PROD_KEY": "s3cr3t-canary"}, target="factory"),
        "credential.production_pattern",
    ),
    (
        lambda e: e.check_environment({"GITLAB_X": "s3cr3t-canary"}, target="sandbox"),
        "credential.sandbox_denied",
    ),
    (
        lambda e: e.check_approval_decision(
            "product_approval", "approve", actor_type="agent", comment=None
        ),
        "approval.ai_actor",
    ),
    (
        lambda e: e.check_approval_decision(
            "product_approval", "reject", actor_type="human", comment=None
        ),
        "approval.comment_required",
    ),
]


@pytest.mark.parametrize(("deny", "rule"), DENIALS)
def test_every_denial_emits_exactly_one_audit_event(audited_engine, policy_sink, deny, rule):
    before = len(policy_sink.violations())
    with pytest.raises(PolicyViolationError) as exc:
        deny(audited_engine)
    events = policy_sink.violations()[before:]
    assert len(events) == 1 and exc.value.rule_id == rule
    event = events[0]
    assert event.metadata["rule_id"] == rule
    assert event.metadata["policy_hash"] == audited_engine.policy_hash
    assert event.actor_type == "system" and event.actor_id == "policy_engine"
    assert "s3cr3t-canary" not in event.model_dump_json()


def test_policy_loaded_event_has_hashes_not_contents():
    sink = RecordingSink()
    engine = make_engine(audit_sink=sink)
    loaded = sink.events[0]
    assert loaded.event_type == "policy.loaded"
    assert loaded.metadata["policy_hash"] == engine.policy_hash
    assert set(loaded.metadata["files"]) == {SEC, RET, "approval_policy.yaml"}
    assert "denied_patterns" not in loaded.model_dump_json()


# ----- self-check ---------------------------------------------------------------------------


def test_selfcheck_offline_passes_on_clean_env(engine):
    report = run_selfcheck(
        engine,
        env={"PATH": "/usr/bin", "OPENROUTER_API_KEY": "x"},
        workspace_root=Path("/nonexistent-root"),
    )
    assert report.ok, report.to_dict()
    assert {c.name for c in report.checks} >= {
        "invariants",
        "factory_environment",
        "policy_directory",
        "credential_boundaries",
        "sandbox_env_checker",
        "retry_consistency",
    }


def test_selfcheck_fails_on_production_names_without_leaking_values(audited_engine, policy_sink):
    report = run_selfcheck(
        audited_engine,
        env={"AWS_SECRET_ACCESS_KEY": "canary-aws-123"},
        workspace_root=Path("/nonexistent-root"),
    )
    assert not report.ok
    text = json.dumps(report.to_dict())
    assert "AWS_SECRET_ACCESS_KEY" in text and "canary-aws-123" not in text
    assert policy_sink.types()[-1] == "policy.selfcheck_failed"


def test_selfcheck_reports_code_policy_contradiction(engine):
    report = run_selfcheck(
        engine,
        env={},
        workspace_root=Path("/nonexistent-root"),
        known_categories={"TIMEOUT": False},
    )
    assert any(c.name == "retry_consistency" and c.status == "fail" for c in report.checks)


def test_selfcheck_warns_on_legacy_setting_drift(engine):
    report = run_selfcheck(
        engine,
        env={},
        workspace_root=Path("/nonexistent-root"),
        legacy_settings={"PM_MAX_VALIDATION_RETRIES": 9},
    )
    assert report.ok and any(c.status == "warn" for c in report.checks)


# ----- architecture -------------------------------------------------------------------------


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize(
    "path",
    sorted(
        p for p in (ROOT / "gtaf_factory" / "policy_engine").glob("*.py") if p.name != "__main__.py"
    )
    + sorted((ROOT / "gtaf_factory" / "factory_common").glob("*.py")),
    ids=lambda p: p.name,
)
def test_policy_engine_never_imports_integrations_or_sandbox(path):
    bad = {
        m
        for m in _imports(path)
        if m.removeprefix("gtaf_factory.").split(".")[0] in {"integrations", "sandbox", "api"}
    }
    assert bad == set(), f"{path.name} imports {bad}"


# ----- ci_gate ---------------------------------------------------------------


def test_the_shipped_policy_treats_a_required_timeout_as_correctable():
    from pathlib import Path

    from gtaf_factory.policy_engine import PolicyEngine
    from tests.policy_support import TEST_WORKSPACE_ROOT

    shipped = PolicyEngine.from_directory(
        Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies",
        workspace_root=TEST_WORKSPACE_ROOT,
    )
    assert shipped.ci_gate().required_timeout == "correctable"


def test_ci_gate_defaults_when_the_section_is_absent(tmp_path):
    from tests.policy_support import mutated_engine

    def mutate(trees):
        del trees["retry_policy.yaml"]["ci_gate"]  # an older policy file

    assert mutated_engine(tmp_path, mutate).ci_gate().required_timeout == "correctable"


def test_ci_gate_can_be_set_to_non_correctable(tmp_path):
    from tests.policy_support import mutated_engine

    def mutate(trees):
        trees["retry_policy.yaml"]["ci_gate"] = {"required_timeout": "non_correctable"}

    assert mutated_engine(tmp_path, mutate).ci_gate().required_timeout == "non_correctable"


@pytest.mark.parametrize("bad", [{"required_timeout": "sometimes"}, {"surprise": 1}, "yes"])
def test_ci_gate_rejects_unknown_values_and_keys(tmp_path, bad):
    from gtaf_factory.policy_engine import PolicyLoadError
    from tests.policy_support import mutated_engine

    def mutate(trees):
        trees["retry_policy.yaml"]["ci_gate"] = bad

    with pytest.raises(PolicyLoadError):
        mutated_engine(tmp_path, mutate)
