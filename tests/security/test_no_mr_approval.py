"""Restriction 2: NO merge-request approval by the factory or any non-human actor."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from gtaf_factory.integrations.gitlab.api_client import GitLabApi, GitLabApiClient
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.policy_engine import PolicyEngine, PolicyViolationError
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner


def _public(cls) -> list[str]:
    return [n for n in dir(cls) if not n.startswith("_")]


def test_no_component_exposes_approval():
    for cls in [GitLabService, GitLabApiClient, GitLabApi, DockerRunner, DockerCli, PolicyEngine]:
        assert [n for n in _public(cls) if "approve" in n.lower()] == []


def test_approve_action_always_denied(policy, policy_events):
    with pytest.raises(PolicyViolationError) as exc:
        policy.check_action("approve_merge_request", component="gitlab_module")
    assert exc.value.rule_id == "action.forbidden"
    assert policy_events.violations()[-1].metadata["rule_id"] == "action.forbidden"


def test_non_human_actors_cannot_decide(policy, policy_events):
    for actor in ["agent", "system", "llm", None, ""]:
        with pytest.raises(PolicyViolationError) as exc:
            policy.check_approval_decision(
                "product_approval", "approve", actor_type=actor, comment="lgtm"
            )
        assert exc.value.rule_id == "approval.ai_actor"
        assert policy_events.violations()[-1].metadata["rule_id"] == "approval.ai_actor"


def test_human_with_allowed_decision_passes(policy):
    policy.check_approval_decision("product_approval", "approve", actor_type="human", comment=None)


def test_invalid_decision_and_missing_comment(policy):
    with pytest.raises(PolicyViolationError) as exc:
        policy.check_approval_decision("product_approval", "merge", actor_type="human", comment="x")
    assert exc.value.rule_id == "approval.decision"
    with pytest.raises(PolicyViolationError) as exc2:
        policy.check_approval_decision(
            "product_approval", "reject", actor_type="human", comment=None
        )
    assert exc2.value.rule_id == "approval.comment_required"


# ----- the approval API path ----------------------------------------------------------------


@pytest.fixture
def api_client(policy, monkeypatch):
    from gtaf_factory.api.main import app
    from gtaf_factory.api.policy import get_policy_engine
    from gtaf_factory.api.routes.workflows import get_workflow_service

    class _NeverCalled:
        def __getattr__(self, name):
            raise AssertionError(f"service.{name} must not run when the policy denies")

    app.dependency_overrides[get_policy_engine] = lambda: policy
    app.dependency_overrides[get_workflow_service] = lambda: _NeverCalled()
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_api_rejects_reject_without_comment_before_recording(api_client, policy_events):
    response = api_client.post(
        f"/workflows/{uuid.uuid4()}/reject-product", json={}, headers={"X-Actor-Id": "alice"}
    )
    assert response.status_code == 422
    assert response.json()["detail"]["rule_id"] == "approval.comment_required"
    assert policy_events.violations()[-1].metadata["rule_id"] == "approval.comment_required"


def test_api_denies_a_non_human_principal(api_client, policy_events, monkeypatch):
    # The API has no authenticated principal *type* yet (see docs/architecture.md, policy engine). Simulate a
    # non-human principal at the one place the actor type enters the policy check.
    from gtaf_factory.api import policy as api_policy

    monkeypatch.setattr(api_policy, "HUMAN_ACTOR_TYPE", "agent")
    response = api_client.post(
        f"/workflows/{uuid.uuid4()}/approve-product", json={}, headers={"X-Actor-Id": "alice"}
    )
    assert response.status_code == 403
    assert response.json()["detail"]["rule_id"] == "approval.ai_actor"
    assert policy_events.violations()[-1].metadata["rule_id"] == "approval.ai_actor"
