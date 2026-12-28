"""Restriction 3: NO merge-request merge (only Draft MRs, never auto-merge)."""

from __future__ import annotations

import json

import pytest
import responses
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.api_client import GitLabApi, GitLabApiClient
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.policy_engine import PolicyEngine, PolicyLoadError, load_policy
from gtaf_factory.policy_engine.invariants import FORBIDDEN_YAML_KEYS
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from tests.policy_support import TEST_WORKSPACE_ROOT, write_policy_dir

BRANCH = "ai-factory/US-001-reading-schedule"


def test_no_merge_capability():
    for cls in [GitLabService, GitLabApiClient, GitLabApi, DockerRunner, DockerCli, PolicyEngine]:
        names = [n for n in dir(cls) if not n.startswith("_") and "merge" in n.lower()]
        assert names in ([], ["create_draft_merge_request"])


def test_merge_action_always_denied(policy, policy_events):
    from gtaf_factory.policy_engine import PolicyViolationError

    with pytest.raises(PolicyViolationError) as exc:
        policy.check_action("merge_merge_request", component="gitlab_module")
    assert exc.value.rule_id == "action.forbidden"
    assert policy_events.violations()[-1].metadata["details"]["action"] == "merge_merge_request"


def test_created_mrs_are_draft(secured_service, fake_gitlab, gitlab_events):
    mr = secured_service.create_draft_merge_request("wf-sec", BRANCH, "Feature", "body")
    assert mr.draft and mr.title.startswith("Draft: ")
    assert "gitlab.mr_created" in gitlab_events.types()


def test_mr_that_is_not_draft_is_a_policy_violation(secured_service, fake_gitlab, gitlab_events):
    from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError

    fake_gitlab.mr_is_draft = False
    with pytest.raises(GitLabIntegrationError) as exc:
        secured_service.create_draft_merge_request("wf-sec", BRANCH, "Feature", "body")
    assert exc.value.category is FailureCategory.POLICY_VIOLATION
    assert "gitlab.policy_violation" in gitlab_events.types()


@responses.activate
def test_mr_payload_never_requests_auto_merge(policy):
    responses.post(
        "https://gitlab.example.com/api/v4/projects/42/merge_requests",
        json={
            "iid": 1,
            "web_url": "u",
            "state": "opened",
            "draft": True,
            "source_branch": BRANCH,
            "target_branch": "main",
            "title": "Draft: t",
        },
        status=201,
    )
    client = GitLabApiClient(
        url="https://gitlab.example.com",
        token=SecretStr("glpat-" + "x" * 20),
        role="mr",
        timeout_seconds=policy.timeout_for("gitlab_api"),
        retry_for=policy.retry_for,
    )
    client.create_mr(
        42, source_branch=BRANCH, target_branch="main", title="Draft: t", description="d"
    )
    body = json.loads(responses.calls[0].request.body)
    assert not any("merge_when" in k or "auto_merge" in k for k in body)
    assert body["title"].startswith("Draft: ")


@pytest.mark.parametrize(
    "key", sorted(k for k in FORBIDDEN_YAML_KEYS if "merge" in k or "approv" in k)
)
def test_no_yaml_key_can_enable_merging(tmp_path, key):
    def mutate(trees):
        trees["approval_policy.yaml"]["gates"]["product_approval"][key] = True

    with pytest.raises(PolicyLoadError) as exc:
        load_policy(write_policy_dir(tmp_path / "p", mutate), workspace_root=TEST_WORKSPACE_ROOT)
    assert exc.value.rule_id == "policy.invariant"
    assert "not configurable" in str(exc.value)
