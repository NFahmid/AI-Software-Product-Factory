"""Integration fixtures: real GitLab, skipped unless configured via env / .env.

Required: GITLAB_TARGET_PROJECT, GITLAB_READ_TOKEN, GITLAB_WRITE_TOKEN,
GITLAB_MR_TOKEN (and GITLAB_URL for self-managed). Use a DISPOSABLE repository.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from pathlib import Path

import pytest

from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.redaction import default_redactor
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine
from tests.integrations.gitlab.integration.cleanup import TestOnlyCleanup


@pytest.fixture(scope="session")
def settings() -> GitLabSettings:
    try:
        cfg = GitLabSettings()
    except Exception as exc:  # misconfigured env must skip, not error
        pytest.skip(f"GitLab integration settings invalid: {type(exc).__name__}")
    missing = [
        name
        for name, value in (
            ("GITLAB_TARGET_PROJECT", cfg.gitlab_target_project),
            ("GITLAB_READ_TOKEN", cfg.gitlab_read_token.get_secret_value()),
            ("GITLAB_WRITE_TOKEN", cfg.gitlab_write_token.get_secret_value()),
            ("GITLAB_MR_TOKEN", cfg.gitlab_mr_token.get_secret_value()),
        )
        if not value
    ]
    if missing:
        pytest.skip(f"GitLab integration not configured (missing {', '.join(missing)})")
    for token in (cfg.gitlab_read_token, cfg.gitlab_write_token, cfg.gitlab_mr_token):
        default_redactor.register(token)
    return cfg


@pytest.fixture
def cleanup(settings: GitLabSettings, policy: PolicyEngine) -> Iterator[TestOnlyCleanup]:
    helper = TestOnlyCleanup(settings, branch_prefix=policy.branch_prefix)
    yield helper
    helper.run()


@pytest.fixture(scope="session")
def policy() -> PolicyEngine:
    """The shipped policy (policies/), exactly as production loads it."""
    return PolicyEngine.from_directory(
        Path(__file__).resolve().parents[4] / "gtaf_factory" / "policies"
    )


@pytest.fixture
def service(settings: GitLabSettings, policy: PolicyEngine) -> GitLabService:
    return GitLabService(settings, policy=policy)


@pytest.fixture
def workspace(settings: GitLabSettings, tmp_path: Path) -> Iterator[Workspace]:
    with WorkspaceManager(tmp_path / "ws").create("it-wf") as ws:
        yield ws


@pytest.fixture
def story_id() -> str:
    return f"US-{random.randint(100000, 999999)}"
