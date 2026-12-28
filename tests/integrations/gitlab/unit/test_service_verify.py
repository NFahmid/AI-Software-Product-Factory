"""Service construction, authentication, repository verification and metadata."""

from __future__ import annotations

import logging

import pytest

from gtaf_factory.integrations.gitlab.api_client import GitLabClients
from gtaf_factory.integrations.gitlab.errors import (
    ConfigurationError,
    FailureCategory,
    GitLabIntegrationError,
    PermissionDeniedError,
)
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from tests.integrations.gitlab.unit.conftest import (
    ALL_TOKENS,
    FakeApi,
    RecordingSink,
    gitlab_service,
    make_project,
    make_settings,
)


def build(tmp_path, state, sink, **settings):
    clients = GitLabClients(
        read=FakeApi("read", state), write=FakeApi("write", state), mr=FakeApi("mr", state)
    )
    return gitlab_service(
        make_settings(tmp_path, **settings),
        audit_sink=sink,
        clients=clients,
        git_runner=GitRunner(allow_local_transport=True),
    )


def expect(category, fn, *a, **kw):
    with pytest.raises(GitLabIntegrationError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


# ----- construction ---------------------------------------------------------------------


def test_empty_target_project_is_a_clear_configuration_error(tmp_path):
    with pytest.raises(ConfigurationError) as exc:
        gitlab_service(make_settings(tmp_path, gitlab_target_project=""))
    assert exc.value.category is FailureCategory.INVALID_INPUT
    assert "GITLAB_TARGET_PROJECT" in exc.value.message


def test_missing_tokens_rejected_when_building_real_clients(tmp_path):
    err = expect(
        FailureCategory.INVALID_INPUT,
        gitlab_service,
        make_settings(tmp_path, gitlab_write_token=""),
    )
    assert "GITLAB_WRITE_TOKEN" in err.message


def test_three_credentials_are_separate_settings(tmp_path):
    settings = make_settings(tmp_path)
    values = {
        settings.gitlab_read_token.get_secret_value(),
        settings.gitlab_write_token.get_secret_value(),
        settings.gitlab_mr_token.get_secret_value(),
    }
    assert len(values) == 3
    assert "glpat" not in repr(settings)  # SecretStr


@pytest.mark.parametrize(
    "url", ["ftp://x", "http://gitlab.com", "https://u:p@gitlab.com", "gitlab"]
)
def test_bad_gitlab_url_rejected(tmp_path, url):
    with pytest.raises(ValueError):
        make_settings(tmp_path, gitlab_url=url)


def test_loopback_http_allowed_and_env_empty_means_unset(tmp_path, monkeypatch):
    assert (
        make_settings(tmp_path, gitlab_url="http://127.0.0.1:8080/").gitlab_url
        == "http://127.0.0.1:8080"
    )
    monkeypatch.setenv("GITLAB_BASE_BRANCH", "")
    # Protected branches are policy, not settings (see policies/security_policy.yaml).
    monkeypatch.setenv("GITLAB_EXTRA_PROTECTED_BRANCHES", "main, stable ,")
    from gtaf_factory.integrations.gitlab.config import GitLabSettings

    s = GitLabSettings(_env_file=None)
    assert s.base_branch_override is None
    assert not hasattr(s, "extra_protected_branches")
    assert not hasattr(s, "gitlab_branch_prefix") and not hasattr(s, "gitlab_max_retries")
    assert s.gitlab_clone_depth is None


# ----- authenticate ---------------------------------------------------------------------


def test_authenticate_uses_each_credential(service, fake_gitlab):
    identity = service.authenticate("wf-1")
    assert {identity.read.role, identity.write.role, identity.mr.role} == {"read", "write", "mr"}
    assert [c for c in fake_gitlab.calls if "get_current_user" in c] == [
        "read.get_current_user",
        "write.get_current_user",
        "mr.get_current_user",
    ]
    assert not any(t in identity.model_dump_json() for t in ALL_TOKENS)


def test_authenticate_failure_is_audited_and_typed(tmp_path, fake_gitlab, sink):
    from gtaf_factory.integrations.gitlab.errors import AuthenticationFailedError

    class Bad(FakeApi):
        def get_current_user(self):
            raise AuthenticationFailedError("401")

    clients = GitLabClients(
        read=FakeApi("read", fake_gitlab),
        write=Bad("write", fake_gitlab),
        mr=FakeApi("mr", fake_gitlab),
    )
    svc = gitlab_service(
        make_settings(tmp_path),
        audit_sink=sink,
        clients=clients,
        git_runner=GitRunner(allow_local_transport=True),
    )
    expect(FailureCategory.GITLAB_AUTH_FAILURE, svc.authenticate, "wf-1")
    assert sink.types() == ["gitlab.failure"]
    assert sink.events[0].metadata["category"] == "GITLAB_AUTH_FAILURE"
    assert sink.events[0].metadata["retryable"] is False


def test_invalid_workflow_id_rejected(service):
    expect(FailureCategory.INVALID_INPUT, service.authenticate, "../etc")
    expect(FailureCategory.INVALID_INPUT, service.verify_repository, "")


# ----- verify_repository ----------------------------------------------------------------


def test_verify_happy_path(service, sink):
    v = service.verify_repository("wf-1")
    assert v.base_branch == "main" and v.base_branch_protected
    assert v.protection_source == "protected_branches_api"
    assert v.write_access_level == 30 and v.mr_access_level == 30
    # union of GitLab-reported, default branch and configured extras
    assert {"main", "master", "develop", "production"} <= set(v.protected_branches)
    assert sink.types() == ["gitlab.repository_verified"]


def test_verify_is_cached_and_force_refresh(service, fake_gitlab):
    service.verify_repository("wf-1")
    n = len(fake_gitlab.calls)
    service.verify_repository("wf-1")
    assert len(fake_gitlab.calls) == n
    service.verify_repository("wf-1", force_refresh=True)
    assert len(fake_gitlab.calls) > n


def test_base_branch_override_used(tmp_path, fake_gitlab, sink):
    svc = build(tmp_path, fake_gitlab, sink, gitlab_base_branch="develop")
    fake_gitlab.protected_list = ["develop"]
    assert svc.verify_repository("wf-1").base_branch == "develop"


def test_missing_base_branch(tmp_path, fake_gitlab, sink):
    fake_gitlab.missing_base = True
    err = expect(
        FailureCategory.REPOSITORY_NOT_FOUND,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )
    assert "main" in err.message


def test_empty_repo_without_override(tmp_path, fake_gitlab, sink):
    from dataclasses import replace

    fake_gitlab.project = replace(fake_gitlab.project, default_branch=None)
    expect(
        FailureCategory.REPOSITORY_NOT_FOUND,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )


@pytest.mark.parametrize("level", [0, 10, 20])
def test_below_developer_is_permission_denied(tmp_path, fake_gitlab, sink, level):
    fake_gitlab.access["write"] = level
    expect(
        FailureCategory.PERMISSION_DENIED,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )


@pytest.mark.parametrize("role", ["write", "mr"])
@pytest.mark.parametrize("level", [40, 50])
def test_maintainer_or_owner_is_policy_violation(tmp_path, fake_gitlab, sink, role, level):
    fake_gitlab.access[role] = level
    err = expect(
        FailureCategory.POLICY_VIOLATION,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )
    assert err.details["credential"] == role
    assert sink.types() == ["gitlab.policy_violation", "gitlab.failure"]


def test_elevated_access_allowed_with_loud_warning(tmp_path, fake_gitlab, sink, caplog):
    fake_gitlab.access["write"] = 40
    svc = build(tmp_path, fake_gitlab, sink, gitlab_allow_elevated_access=True)
    with caplog.at_level(logging.WARNING):
        v = svc.verify_repository("wf-1")
    assert v.write_access_level == 40 and v.elevated_access_allowed
    assert any(
        "ELEVATED ACCESS" in r.message and r.levelno == logging.WARNING for r in caplog.records
    )


def test_unprotected_base_branch_is_policy_violation(tmp_path, fake_gitlab, sink):
    fake_gitlab.protected_list = ["something-else"]
    err = expect(
        FailureCategory.POLICY_VIOLATION,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )
    assert "not protected" in err.message


def test_protected_wildcard_pattern_counts(tmp_path, fake_gitlab, sink):
    fake_gitlab.protected_list = ["m*"]
    assert build(tmp_path, fake_gitlab, sink).verify_repository("wf-1").base_branch_protected


def test_fallback_to_branch_api_when_protected_branches_forbidden(tmp_path, fake_gitlab, sink):
    fake_gitlab.protected_list = PermissionDeniedError("403")
    v = build(tmp_path, fake_gitlab, sink).verify_repository("wf-1")
    assert v.protection_source == "branch_api" and v.base_branch_protected


def test_fallback_still_rejects_unprotected(tmp_path, fake_gitlab, sink):
    fake_gitlab.protected_list = PermissionDeniedError("403")
    fake_gitlab.branch_protected = False
    expect(
        FailureCategory.POLICY_VIOLATION,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/g/p.git",  # token would be sent to another host
        "https://u:p@gitlab.example.com/g/p.git",
        "http://gitlab.example.com/g/p.git",
        "ssh://git@gitlab.example.com/g/p.git",
    ],
)
def test_clone_url_must_be_plain_https_on_configured_host(tmp_path, fake_gitlab, sink, url):
    fake_gitlab.project = make_project(url)
    expect(
        FailureCategory.POLICY_VIOLATION,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-1",
    )


# ----- metadata -------------------------------------------------------------------------


def test_metadata_is_compact_and_secret_free(service):
    meta = service.get_repository_metadata("wf-1")
    assert meta.project_id == 42 and meta.base_branch == "main"
    assert meta.description is not None and len(meta.description) <= 500
    dumped = meta.model_dump_json()
    assert not any(t in dumped for t in ALL_TOKENS)
    assert "@" not in meta.web_url


def test_failures_do_not_leak_across_events(tmp_path, fake_gitlab):
    sink = RecordingSink()
    fake_gitlab.access["mr"] = 50
    expect(
        FailureCategory.POLICY_VIOLATION,
        build(tmp_path, fake_gitlab, sink).verify_repository,
        "wf-9",
    )
    assert all(e.workflow_id == "wf-9" and e.actor_id == "gitlab_integration" for e in sink.events)


def test_file_transport_clone_url_rejected_by_default_runner(tmp_path, fake_gitlab, sink):
    fake_gitlab.project = make_project("file:///etc/passwd")
    clients = GitLabClients(
        read=FakeApi("read", fake_gitlab),
        write=FakeApi("write", fake_gitlab),
        mr=FakeApi("mr", fake_gitlab),
    )
    svc = gitlab_service(
        make_settings(tmp_path), audit_sink=sink, clients=clients, git_runner=GitRunner()
    )
    expect(FailureCategory.POLICY_VIOLATION, svc.verify_repository, "wf-1")


# ----- get_remote_ref_sha (read-only) --------------------------------------------------


def test_get_remote_ref_sha_uses_the_read_credential_only(service, fake_gitlab):
    fake_gitlab.calls.clear()
    assert service.get_remote_ref_sha("wf-1", "main") == "a" * 40
    assert service.get_remote_ref_sha("wf-1", "refs/heads/main") == "a" * 40
    branch_calls = [c for c in fake_gitlab.calls if c.endswith(".get_branch")]
    assert branch_calls and all(c.startswith("read.") for c in branch_calls)


@pytest.mark.parametrize("ref", ["", "../etc/passwd", "a b", "x..y", "-rf"])
def test_get_remote_ref_sha_validates_the_ref(service, ref):
    expect(FailureCategory.INVALID_INPUT, service.get_remote_ref_sha, "wf-1", ref)


def test_get_remote_ref_sha_missing_branch_is_not_found(tmp_path, fake_gitlab, sink):
    svc = build(tmp_path, fake_gitlab, sink)
    svc.verify_repository("wf-1")
    fake_gitlab.missing_base = True
    expect(FailureCategory.REPOSITORY_NOT_FOUND, svc.get_remote_ref_sha, "wf-1", "main")


def test_get_remote_ref_sha_rejects_a_response_without_a_sha(service, fake_gitlab, monkeypatch):
    from gtaf_factory.integrations.gitlab.api_client import BranchApiInfo

    def no_sha(self, project_id, branch):
        return BranchApiInfo(name=branch, protected=True, commit_sha=None)

    monkeypatch.setattr(FakeApi, "get_branch", no_sha)
    service.verify_repository("wf-1")
    expect(FailureCategory.GIT_COMMAND_FAILED, service.get_remote_ref_sha, "wf-1", "main")
