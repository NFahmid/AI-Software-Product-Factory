"""The hard-coded invariants: frozen, complete and not configurable."""

from __future__ import annotations

import re

import pytest

from gtaf_factory.policy_engine import invariants as inv
from gtaf_factory.policy_engine import rules


def test_always_protected_branches():
    assert inv.ALWAYS_PROTECTED_BRANCHES == frozenset({"main", "master"})
    assert isinstance(inv.ALWAYS_PROTECTED_BRANCHES, frozenset)


def test_forbidden_actions_cover_the_five_restrictions():
    assert {
        "push_protected_branch",
        "force_push",
        "approve_merge_request",
        "merge_merge_request",
        "mark_merge_request_ready",
        "deploy_production",
        "use_production_credentials",
        "modify_protected_branch_settings",
        "modify_ci_variables",
        "delete_branch",
        "delete_project",
        "create_access_token",
    } == inv.FORBIDDEN_ACTIONS
    assert not inv.FORBIDDEN_ACTIONS & inv.ALLOWED_ACTIONS


def test_never_allowed_tools():
    assert inv.NEVER_ALLOWED_TOOLS == frozenset(
        {"gitlab_api", "docker", "deploy", "browser", "web_fetch", "web_search"}
    )
    assert not inv.NEVER_ALLOWED_TOOLS & inv.KNOWN_TOOLS


def test_minimum_forbidden_file_patterns():
    assert inv.MIN_FORBIDDEN_FILE_PATTERNS == (
        ".env",
        ".env.*",
        "*.pem",
        "*.key",
        "id_rsa*",
        "*.p12",
        "*.pfx",
        ".npmrc",
        "credentials.json",
    )


def test_production_patterns_match():
    for name in [
        "PROD_DB_PASSWORD",
        "PRODUCTION_URL",
        "DB_PROD",
        "API_PRODUCTION_KEY",
        "DEPLOY_TOKEN",
        "KUBECONFIG",
        "KUBE_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AZURE_CLIENT_SECRET",
        "GCP_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "TF_VAR_db",
        "TERRAFORM_TOKEN",
        "HEROKU_API_KEY",
        "VERCEL_TOKEN",
        "NETLIFY_AUTH_TOKEN",
        "CI_DEPLOY_PASSWORD",
        "prod_secret",
    ]:
        assert any(
            re.search(p, name, re.IGNORECASE) for p in inv.MIN_PRODUCTION_CREDENTIAL_PATTERNS
        )


def test_production_patterns_do_not_match_ordinary_names():
    for name in [
        "OPENROUTER_API_KEY",
        "DATABASE_URL",
        "GITLAB_READ_TOKEN",
        "PRODUCT_NAME",
        "HOME",
        "REPRODUCE",
    ]:
        assert not any(
            re.search(p, name, re.IGNORECASE) for p in inv.MIN_PRODUCTION_CREDENTIAL_PATTERNS
        )


def test_sandbox_deny_lists_match_day3_list():
    assert inv.ALWAYS_DENIED_ENV_PREFIXES_FOR_SANDBOX == (
        "GITLAB_",
        "GITHUB_",
        "DATABASE_",
        "DB_",
        "POSTGRES",
        "PG",
        "AWS_",
        "GCP_",
        "AZURE_",
        "SSH_",
        "DOCKER_",
        "KUBE",
        "FACTORY_",
    )
    assert inv.ALWAYS_DENIED_ENV_SUBSTRINGS_FOR_SANDBOX == ("PASSWORD", "PRIVATE_KEY")


def test_non_retryable_categories():
    assert {
        "INVALID_INPUT",
        "GITLAB_AUTH_FAILURE",
        "PERMISSION_DENIED",
        "REPOSITORY_NOT_FOUND",
        "POLICY_VIOLATION",
        "BRANCH_ALREADY_EXISTS",
        "NO_CHANGES",
        "GIT_CONFLICT",
        "IMAGE_NOT_FOUND",
    } <= inv.NON_RETRYABLE_CATEGORIES


def test_hard_caps():
    assert inv.HARD_CAPS["review_iterations"] == 5
    assert inv.HARD_CAPS["retry_max_attempts"] == 10
    assert dict(inv.TIMEOUT_BOUNDS_SECONDS) == {
        "llm_call": (5, 600),
        "gitlab_api": (5, 120),
        "git_command": (10, 900),
        "docker_cli": (5, 120),
        "sandbox_agent": (60, 3600),
        "sandbox_validation": (30, 1800),
        "ci_step": (30, 1800),
    }
    with pytest.raises(TypeError):
        inv.HARD_CAPS["review_iterations"] = 99  # type: ignore[index]


def test_forbidden_yaml_keys():
    for key in (
        "allow_merge",
        "allow_approve",
        "allow_force_push",
        "allow_production_deploy",
        "allow_deploy",
        "enable_merge",
        "enable_approval",
        "protected_branches_override",
        "unprotect",
    ):
        assert key in inv.FORBIDDEN_YAML_KEYS


def test_rule_ids_are_the_stable_catalogue():
    expected = {
        "branch.protected",
        "branch.prefix",
        "branch.pattern",
        "branch.base",
        "mr.target_not_allowed",
        "mr.target_missing",
        "command.shape",
        "command.not_allowed",
        "command.denied_executable",
        "command.denied_pattern",
        "command.git_subcommand",
        "tool.unknown",
        "tool.not_allowed",
        "tool.never_allowed",
        "credential.component",
        "credential.not_allowed",
        "credential.production_pattern",
        "credential.sandbox_denied",
        "action.forbidden",
        "change.path_forbidden",
        "approval.ai_actor",
        "approval.decision",
        "approval.comment_required",
        "policy.invariant",
    }
    assert rules.ALL_RULE_IDS == expected
