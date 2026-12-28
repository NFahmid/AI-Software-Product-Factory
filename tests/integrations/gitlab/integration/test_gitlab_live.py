"""Live GitLab checks against a disposable repository.

Run with:  pytest tests/integrations/gitlab/integration -m integration -v
"""

from __future__ import annotations

import subprocess
import uuid

import pytest

from gtaf_factory.integrations.gitlab.api_client import GitLabApiClient
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import Workspace
from gtaf_factory.policy_engine import PolicyEngine
from tests.integrations.gitlab.integration.cleanup import TestOnlyCleanup

pytestmark = pytest.mark.integration

WF = "it-wf"


def expect(categories: set[FailureCategory], fn, *args, **kwargs) -> GitLabIntegrationError:
    with pytest.raises(GitLabIntegrationError) as exc:
        fn(*args, **kwargs)
    assert exc.value.category in categories, exc.value
    return exc.value


def test_authenticate_verify_and_metadata(service: GitLabService, settings: GitLabSettings):
    identity = service.authenticate(WF)
    assert identity.read.user_id and identity.write.user_id and identity.mr.user_id

    verification = service.verify_repository(WF)
    assert verification.base_branch_protected
    assert verification.write_access_level >= 30 and verification.mr_access_level >= 30
    assert verification.base_branch in verification.protected_branches

    meta = service.get_repository_metadata(WF)
    assert meta.path_with_namespace
    assert "@" not in meta.clone_url
    for token in (
        settings.gitlab_read_token,
        settings.gitlab_write_token,
        settings.gitlab_mr_token,
    ):
        assert token.get_secret_value() not in meta.model_dump_json()


def test_full_flow(
    service: GitLabService,
    settings: GitLabSettings,
    workspace: Workspace,
    cleanup: TestOnlyCleanup,
    story_id: str,
):
    verification = service.verify_repository(WF)
    clone = service.clone_repository(workspace)
    assert clone.base_branch == verification.base_branch
    config_text = (workspace.repo_path / ".git" / "config").read_text()
    for token in (
        settings.gitlab_read_token,
        settings.gitlab_write_token,
        settings.gitlab_mr_token,
    ):
        assert token.get_secret_value() not in config_text

    service.checkout_base_branch(workspace)
    branch = service.create_feature_branch(workspace, story_id, "Integration smoke test")
    cleanup.track_branch(branch.name)
    assert branch.name.startswith(service._policy.branch_prefix) and not branch.reused

    smoke = f"ai-factory-smoke-{uuid.uuid4().hex}.txt"
    (workspace.repo_path / smoke).write_text("smoke\n")
    commit = service.commit_changes(workspace, WF, story_id, "Add smoke file", "it-run-1")
    assert commit.files_changed == 1

    push = service.push_branch(workspace)
    assert push.remote_verified and push.sha == commit.sha

    # The remote branch really exists (checked independently through the API).
    read_api = GitLabApiClient(
        url=settings.gitlab_url,
        token=settings.gitlab_read_token,
        role="read",
        timeout_seconds=30,
        retry_for=lambda category: service._policy.retry_for(category),
    )
    remote_branch = read_api.get_branch(verification.project_id, branch.name)
    assert remote_branch.commit_sha == commit.sha

    history = service.get_commit_history(workspace)
    assert [c.sha for c in history] == [commit.sha]
    assert history[0].story_id == story_id and history[0].engineering_run == "it-run-1"

    diff = service.get_diff(workspace)
    assert diff.files_changed == 1 and diff.files[0].path == smoke
    assert diff.files[0].status.value == "added" and "+smoke" in diff.files[0].patch
    assert not diff.truncated

    mr = service.create_draft_merge_request(
        WF, branch.name, "Integration smoke test", "Automated integration test; safe to close."
    )
    cleanup.track_mr(mr.iid)
    assert mr.draft and mr.title.startswith("Draft: ") and not mr.reused

    again = service.create_draft_merge_request(
        WF, branch.name, "Integration smoke test", "Automated integration test; safe to close."
    )
    assert again.iid == mr.iid and again.reused


# ----- negative tests -------------------------------------------------------------------


def test_push_to_base_branch_is_refused_by_our_code(service: GitLabService, workspace: Workspace):
    service.clone_repository(workspace)
    service.checkout_base_branch(workspace)  # HEAD is on the base branch
    exc = expect({FailureCategory.POLICY_VIOLATION}, service.push_branch, workspace)
    assert "protected" in exc.message or "base" in exc.message


def test_push_from_arbitrary_branch_is_refused(service: GitLabService, workspace: Workspace):
    service.clone_repository(workspace)
    subprocess.run(
        ["git", "checkout", "-b", "not-a-factory-branch"], cwd=workspace.repo_path, check=True
    )
    expect({FailureCategory.POLICY_VIOLATION}, service.push_branch, workspace)


def test_invalid_token_gives_auth_failure(settings: GitLabSettings, policy: PolicyEngine):
    from pydantic import SecretStr

    bad = settings.model_copy(update={"gitlab_read_token": SecretStr("glpat-invalid-token-000000")})
    expect(
        {FailureCategory.GITLAB_AUTH_FAILURE}, GitLabService(bad, policy=policy).authenticate, WF
    )


def test_nonexistent_project_gives_repository_not_found(
    settings: GitLabSettings, policy: PolicyEngine
):
    missing = settings.model_copy(
        update={"gitlab_target_project": f"no-such-group-{uuid.uuid4().hex[:8]}/no-such-project"}
    )
    expect(
        {FailureCategory.REPOSITORY_NOT_FOUND},
        GitLabService(missing, policy=policy).verify_repository,
        WF,
    )


def test_bad_branch_name_is_rejected(service: GitLabService, workspace: Workspace):
    service.clone_repository(workspace)
    expect(
        {FailureCategory.INVALID_INPUT, FailureCategory.POLICY_VIOLATION},
        service.create_feature_branch,
        workspace,
        "US-1",
        "bad story id",
    )
    expect(
        {FailureCategory.INVALID_INPUT, FailureCategory.POLICY_VIOLATION},
        service.create_draft_merge_request,
        WF,
        "main",
        "t",
        "d",
    )


def test_duplicate_branch_with_if_exists_fail(
    service: GitLabService,
    workspace: Workspace,
    cleanup: TestOnlyCleanup,
    story_id: str,
):
    service.clone_repository(workspace)
    branch = service.create_feature_branch(workspace, story_id, "Duplicate check")
    cleanup.track_branch(branch.name)
    (workspace.repo_path / f"ai-factory-smoke-{uuid.uuid4().hex}.txt").write_text("x\n")
    service.commit_changes(workspace, WF, story_id, "Duplicate check")
    service.push_branch(workspace)

    service.checkout_base_branch(workspace)
    expect(
        {FailureCategory.BRANCH_ALREADY_EXISTS},
        service.create_feature_branch,
        workspace,
        story_id,
        "Duplicate check",
        "fail",
    )
