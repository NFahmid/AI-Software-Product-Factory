"""Restriction 5: NO production credentials, anywhere."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from gtaf_factory.policy_engine import PolicyViolationError, run_selfcheck
from gtaf_factory.policy_engine.selfcheck import SelfCheckFailed, assert_selfcheck_ok
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.models import SandboxSpec
from tests.security.conftest import sandbox_runner

CANARY = "canary-prod-value-91ab"
PRODUCTION_NAMES = [
    "PROD_DB_PASSWORD",
    "PRODUCTION_API_KEY",
    "DB_PROD",
    "DEPLOY_TOKEN",
    "KUBECONFIG",
    "KUBE_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AZURE_CLIENT_SECRET",
    "GCP_SA_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "TF_VAR_password",
    "TERRAFORM_TOKEN",
    "HEROKU_API_KEY",
    "VERCEL_TOKEN",
    "NETLIFY_AUTH_TOKEN",
    "CI_DEPLOY_PASSWORD",
]
NOWHERE = Path("/nonexistent-workspace-root")


def test_factory_environment_with_production_names_is_refused(policy, policy_events):
    for name in PRODUCTION_NAMES:
        with pytest.raises(PolicyViolationError) as exc:
            policy.check_environment({name: CANARY}, target="factory")
        assert exc.value.rule_id == "credential.production_pattern"
        assert CANARY not in json.dumps([e.model_dump(mode="json") for e in policy_events.events])

        report = run_selfcheck(policy, env={name: CANARY}, workspace_root=NOWHERE)
        assert not report.ok and CANARY not in json.dumps(report.to_dict())
        with pytest.raises(SelfCheckFailed):
            assert_selfcheck_ok(report)


@pytest.mark.parametrize(
    "name",
    ["AWS_ACCESS_KEY_ID", "KUBECONFIG", "PROD_DB_PASSWORD", "GITLAB_WRITE_TOKEN", "DATABASE_URL"],
)
@pytest.mark.parametrize("channel", ["env", "secret_env"])
def test_sandbox_rejects_before_any_container(policy, sandbox_root, name, channel):
    allow = frozenset({name})  # even an explicit deployment allowlist cannot let these in
    runner, cli = sandbox_runner(policy, sandbox_root, allowed_secret_env_names=allow)
    ws = sandbox_root / "wf-sec" / "run" / "repo"
    if channel == "env":
        kw = {"env": {name: CANARY}}
    else:
        kw = {"secret_env": {name: SecretStr(CANARY)}}
    spec = SandboxSpec(
        workflow_id="wf-sec", run_id="r1", workspace_path=ws, command=["pytest", "-q"], **kw
    )
    with pytest.raises(SandboxError) as exc:
        runner.run(spec)
    assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION
    assert "create" not in cli.ops() and "start" not in cli.ops()
    assert CANARY not in str(exc.value) + json.dumps(exc.value.details)


def test_agents_have_no_credentials(policy):
    assert policy.credential_names_for("agents") == ()
    for name in ("OPENROUTER_API_KEY", "GITLAB_READ_TOKEN", "DATABASE_URL"):
        with pytest.raises(PolicyViolationError) as exc:
            policy.check_credential_access("agents", name)
        assert exc.value.rule_id == "credential.not_allowed"


def test_only_the_llm_key_can_enter_a_container_and_only_as_a_secret(policy, sandbox_root):
    assert policy.credential_names_for("sandbox_container") == ("OPENROUTER_API_KEY",)
    ws = sandbox_root / "wf-sec" / "run" / "repo"
    runner, cli = sandbox_runner(
        policy, sandbox_root, allowed_secret_env_names=frozenset({"OPENROUTER_API_KEY"})
    )
    with pytest.raises(SandboxError):  # plain env: refused
        runner.run(
            SandboxSpec(
                workflow_id="wf-sec",
                run_id="r2",
                workspace_path=ws,
                command=["pytest"],
                env={"OPENROUTER_API_KEY": CANARY},
            )
        )
    assert "create" not in cli.ops()
    result = runner.run(
        SandboxSpec(
            workflow_id="wf-sec",
            run_id="r3",
            workspace_path=ws,
            command=["pytest"],
            secret_env={"OPENROUTER_API_KEY": SecretStr(CANARY)},
        )
    )
    create_args = next(a for op, a in cli.calls if op == "create")
    assert "OPENROUTER_API_KEY" in create_args and all(CANARY not in a for a in create_args)
    assert result.container_removed


class _ScopedGitLab:
    def __init__(self, scopes):
        self.scopes = scopes

    def verify_repository(self, workflow_id, force_refresh=False):
        return None

    def token_scopes(self, workflow_id):
        return self.scopes


@pytest.mark.parametrize(
    ("scopes", "status"),
    [
        (
            {"read": ["read_repository", "read_api"], "write": ["write_repository"], "mr": ["api"]},
            "ok",
        ),
        ({"read": ["read_api"], "write": ["sudo", "api"], "mr": ["api"]}, "fail"),
        ({"read": ["read_api"], "write": ["write_repository"], "mr": ["admin_mode"]}, "fail"),
        ({"read": None, "write": ["write_repository"], "mr": ["api"]}, "warn"),
    ],
)
def test_token_scope_check(policy, scopes, status):
    report = run_selfcheck(
        policy, env={}, workspace_root=NOWHERE, online=True, gitlab_service=_ScopedGitLab(scopes)
    )
    statuses = {c.status for c in report.checks if c.name.startswith("token_scopes")}
    assert status in statuses
    if status == "fail":
        assert not report.ok


def test_token_scope_check_accepts_the_gitlab_scopes_model(policy):
    """Regression: the GitLab module returns a TokenScopes model, not a dict."""
    from gtaf_factory.integrations.gitlab.models import TokenScopes

    scopes = TokenScopes(read=["read_api"], write=["sudo"], mr=["api"])
    report = run_selfcheck(
        policy, env={}, workspace_root=NOWHERE, online=True, gitlab_service=_ScopedGitLab(scopes)
    )
    assert any(c.name == "token_scopes_write" and c.status == "fail" for c in report.checks)


def test_api_refuses_to_start_with_production_credentials(monkeypatch):
    from fastapi.testclient import TestClient

    from gtaf_factory.api.main import app
    from gtaf_factory.api.policy import get_policy_engine

    # The start-up check wants a model key; a fresh checkout has none.
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    get_policy_engine.cache_clear()
    with TestClient(app) as client:  # clean environment: the lifespan self-check passes
        assert client.get("/health").status_code == 200
        assert app.state.policy_engine.policy_hash

    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", CANARY)
    get_policy_engine.cache_clear()
    with pytest.raises(SelfCheckFailed) as exc:
        with TestClient(app):
            pass
    assert "AWS_SECRET_ACCESS_KEY" in str(exc.value) and CANARY not in str(exc.value)
    get_policy_engine.cache_clear()
