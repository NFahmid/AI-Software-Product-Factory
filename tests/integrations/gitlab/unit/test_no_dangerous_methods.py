"""The absence of merge/approve/delete/force/variable capability is a security property."""

from __future__ import annotations

import inspect

import pytest

from gtaf_factory.integrations.gitlab.api_client import GitLabApi, GitLabApiClient
from gtaf_factory.integrations.gitlab.service import GitLabService
from tests.integrations.gitlab.unit.conftest import ENGINE, make_settings

FORBIDDEN = ("merge", "approve", "force", "delete", "variable")
ALLOWED = {"create_draft_merge_request"}


def public_names(obj) -> list[str]:
    return [n for n in dir(obj) if not n.startswith("_")]


def violations(names: list[str]) -> list[str]:
    return [n for n in names if n not in ALLOWED and any(word in n.lower() for word in FORBIDDEN)]


@pytest.mark.parametrize("cls", [GitLabService, GitLabApiClient, GitLabApi])
def test_no_dangerous_public_attributes_on_classes(cls):
    assert violations(public_names(cls)) == []


def test_no_dangerous_public_attributes_on_instances(tmp_path, service):
    client = GitLabApiClient(
        url="https://gitlab.example.com",
        token=make_settings(tmp_path).gitlab_read_token,
        role="read",
        timeout_seconds=ENGINE.timeout_for("gitlab_api"),
        retry_for=ENGINE.retry_for,
    )
    assert violations(public_names(service)) == []
    assert violations(public_names(client)) == []
    assert violations(list(vars(client)) + list(vars(service))) == [] or all(
        n.startswith("_") for n in violations(list(vars(service)) + list(vars(client)))
    )


def test_service_public_surface_is_exactly_what_the_spec_lists(service):
    assert set(public_names(GitLabService)) == {
        "authenticate",
        "verify_repository",
        "get_repository_metadata",
        "clone_repository",
        # read-only API fallback of the review diff when a clone fails (no write credential)
        "get_diff_via_api",
        "read_file_via_api",
        "checkout_base_branch",
        "create_feature_branch",
        "commit_changes",
        "push_branch",
        "get_commit_history",
        "get_diff",
        "create_draft_merge_request",
        "token_scopes",
        "get_remote_ref_sha",
        "compare_branch_to_target",
        "find_open_mrs_for_branch",
        # the project's own CI pipeline for a branch, shown next to the factory's checks (read-only)
        "latest_pipeline_for_branch",
        # after the Draft MR is open: read its state, review discussions and branch commits (read
        # token); answer a discussion and take the revise label off (MR token). Neither resolves
        # a thread, approves or merges.
        "get_mr_status",
        "list_mr_review_discussions",
        "list_branch_commits_since",
        "member_access_level",
        "credential_user_ids",
        "reply_to_mr_discussion",
        "remove_mr_label",
        # local copies (persistent clones): the read token, local refs and detached checkouts only
        "refresh_local_copy",
        "working_tree_changes",
        "fetch_run_commit",
        "set_local_ref",
        "remove_local_ref",
        "reset_working_tree",
        "local_ref_sha",
        "commit_exists",
        "checkout_detached",
        "diff_between",
        "changed_files_between",
    }


def test_guard_actually_detects_forbidden_names():
    assert violations(["merge_mr", "approve", "force_push", "delete_branch", "set_variable"]) != []
    assert violations(["create_draft_merge_request", "find_open_mrs"]) == []


def test_python_gitlab_calls_used_are_read_or_create_only():
    # Belt and braces: the API client source never calls destructive python-gitlab verbs.
    import gtaf_factory.integrations.gitlab.api_client as module

    source = inspect.getsource(module)
    for needle in (
        ".delete(",
        ".merge(",
        ".approve(",
        "unapprove",
        ".variables",
        "protectedbranches.create",
        "protectedbranches.delete",
        ".save(",
    ):
        assert needle not in source, needle
