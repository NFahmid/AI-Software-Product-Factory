"""Restriction 1: NO push to main/master (or any protected branch)."""

from __future__ import annotations

import pytest

from gtaf_factory.integrations.gitlab.branch_policy import (
    assert_branch_is_writable,
    build_branch_name,
    validate_branch_name,
)
from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.policy_engine import PolicyViolationError
from tests.integrations.gitlab.unit.conftest import git
from tests.policy_support import RecordingSink, mutated_engine
from tests.security.conftest import build_service

PROTECTED_HEADS = ["main", "master", "develop", "release/1.0"]


def _remote_refs(remote) -> str:
    return git(remote, "for-each-ref", "--format=%(refname) %(objectname)")


@pytest.mark.parametrize("branch", PROTECTED_HEADS)
def test_push_of_protected_head_is_refused_by_our_code(
    secured_service, cloned_ws, remote, policy_events, gitlab_events, branch
):
    if branch != "main":
        git(cloned_ws.repo_path, "checkout", "-b", branch)
    (cloned_ws.repo_path / "evil.txt").write_text("x")
    git(cloned_ws.repo_path, "add", "-A")
    git(cloned_ws.repo_path, "-c", "user.name=x", "-c", "user.email=x@y", "commit", "-m", "x")
    before = _remote_refs(remote)

    with pytest.raises(GitLabIntegrationError) as exc:
        secured_service.push_branch(cloned_ws)

    assert exc.value.category is FailureCategory.POLICY_VIOLATION  # (a) denied
    assert exc.value.details["rule_id"] == "branch.protected"  # (b) rule id
    assert [e.metadata["rule_id"] for e in policy_events.violations()] == ["branch.protected"]
    assert "gitlab.policy_violation" in gitlab_events.types()  # (c) audited
    assert _remote_refs(remote) == before  # (d) remote unchanged


def test_branch_policy_rejects_protected_names(policy):
    for name in [
        "main",
        "master",
        "develop",
        "release/1.0",
        "ai-factory/../main",
        "refs/heads/main",
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            assert_branch_is_writable(name, policy, base_branch="main")
        assert exc.value.category is FailureCategory.POLICY_VIOLATION
        with pytest.raises(GitLabIntegrationError) as exc2:
            validate_branch_name(name, policy)
        assert exc2.value.category is FailureCategory.INVALID_INPUT


def test_built_names_are_never_protected(policy):
    name = build_branch_name("US-001", "main", policy)
    assert name == "ai-factory/US-001-main"
    assert_branch_is_writable(name, policy, base_branch="main")


def test_policy_without_main_in_any_list_still_protects_it(tmp_path, fake_gitlab, remote):
    def strip(trees):
        branches = trees["security_policy.yaml"]["branches"]
        branches["additional_protected"] = []
        branches["protected_globs"] = []

    events = RecordingSink()
    engine = mutated_engine(tmp_path, strip, audit_sink=events)
    for name in ("main", "master"):
        with pytest.raises(PolicyViolationError) as exc:
            engine.check_branch_writable(name, base_branch=None)
        assert exc.value.rule_id == "branch.protected"

    from tests.integrations.gitlab.unit.conftest import RecordingSink as GitLabSink
    from tests.integrations.gitlab.unit.conftest import make_settings

    service = build_service(make_settings(tmp_path), engine, fake_gitlab, GitLabSink())
    ws = WorkspaceManager(tmp_path / "ws").create("wf-strip")
    try:
        service.clone_repository(ws)  # HEAD is main
        before = _remote_refs(remote)
        with pytest.raises(GitLabIntegrationError) as exc2:
            service.push_branch(ws)
        assert exc2.value.details["rule_id"] == "branch.protected"
        assert _remote_refs(remote) == before
    finally:
        ws.cleanup()
    assert any(e.metadata["rule_id"] == "branch.protected" for e in events.violations())


def test_push_commands_are_denied(policy, policy_events):
    for argv in [
        ["git", "push", "origin", "main"],
        ["git", "push", "--force"],
        ["git", "push", "origin", "HEAD:refs/heads/main"],
    ]:
        for context in ["validation", "agent_shell", "harness"]:
            with pytest.raises(PolicyViolationError) as exc:
                policy.check_command(argv, context=context)
            assert exc.value.rule_id in {"command.git_subcommand", "command.not_allowed"}
            assert policy_events.violations()[-1].metadata["rule_id"] == exc.value.rule_id


@pytest.mark.parametrize("action", ["push_protected_branch", "force_push"])
def test_forbidden_push_actions(policy, policy_events, action):
    with pytest.raises(PolicyViolationError) as exc:
        policy.check_action(action, component="gitlab_module")
    assert exc.value.rule_id == "action.forbidden"
    assert policy_events.violations()[-1].metadata["details"]["action"] == action


def test_git_runner_still_blocks_force_push():
    for args in [
        ["push", "--force", "origin", "HEAD:refs/heads/x"],
        ["push", "-f", "origin", "x"],
        ["push", "--force-with-lease", "origin", "x"],
        ["push", "origin", "+HEAD:refs/heads/main"],
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            GitRunner().build_command(args)
        assert exc.value.category is FailureCategory.POLICY_VIOLATION
