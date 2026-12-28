"""Security review: protected branches, merge/approve, Draft.

These add to the five-restriction suite next to them (test_no_push_to_protected.py,
test_no_mr_merge.py, test_no_mr_approval.py): they try the names the MR target makes
relevant (``dev``) and the near-misses of the ``ai-factory/`` prefix, and they look beyond the
Python packages the tripwire reads. See docs/architecture.md, operating assumptions and limits.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import normalise_mr_title
from tests.integrations.gitlab.unit.conftest import git

ROOT = Path(__file__).resolve().parents[2]

# Item 1: every one of these is something a model (or a hand-edited workspace) could be on when
# the trusted side pushes. None is an ``ai-factory/US-<n>-<slug>`` name.
NOT_FEATURE_BRANCHES = [
    "dev",
    "production",
    "staging",
    "develop",
    "feature/x",
    "hotfix/x",
    "ai-factory-x",  # the prefix without its slash
    "AI-FACTORY/US-001-x",  # wrong case
    "ai-factory/us-001-x",  # not a story id
    "ai-factory/US-001-X",  # the slug is lower-case
    "ai-factory/US-001",  # no slug
]


def _remote_refs(remote: Path) -> str:
    return git(remote, "for-each-ref", "--format=%(refname) %(objectname)")


def test_no_branch_outside_the_ai_factory_naming_can_be_pushed(
    secured_service, cloned_ws, remote, policy_events
):
    (cloned_ws.repo_path / "evil.txt").write_text("x")
    git(cloned_ws.repo_path, "add", "-A")
    git(cloned_ws.repo_path, "-c", "user.name=x", "-c", "user.email=x@y", "commit", "-m", "x")
    before = _remote_refs(remote)

    for branch in NOT_FEATURE_BRANCHES:
        git(cloned_ws.repo_path, "checkout", "-q", "-B", branch)
        with pytest.raises(GitLabIntegrationError) as exc:
            secured_service.push_branch(cloned_ws)
        assert exc.value.category is FailureCategory.POLICY_VIOLATION, branch
        assert _remote_refs(remote) == before, branch  # nothing reached the remote

    assert len(policy_events.violations()) == len(NOT_FEATURE_BRANCHES)  # each one audited


def test_dev_is_a_protected_branch_in_the_shipped_policy(policy):
    assert policy.is_protected_branch("dev") and policy.is_protected_branch("main")
    assert policy.is_protected_branch("DEV") and policy.is_protected_branch("refs/heads/dev")


# Item 2: nothing in the repository, in any language, calls a merge or approve endpoint.
_FORBIDDEN_PATHS = re.compile(
    r"/merge(?![\w-])|/approve(?![\w-])|/unapprove|merge_when_pipeline_succeeds|accept_merge"
)


def test_no_script_or_config_outside_the_python_packages_reaches_a_merge_or_approve_endpoint():
    candidates = [
        p
        for pattern in ("*.sh", "*.yml", "*.yaml", "*.json", "*.toml", "Dockerfile*")
        for p in ROOT.rglob(pattern)
        if not set(p.relative_to(ROOT).parts)
        & {".venv", "tests", "docs", "node_modules", ".git", "reports", "__pycache__"}
        and not any(part.startswith(".") for part in p.relative_to(ROOT).parts)
    ]
    assert candidates, "the scan found nothing to read"
    hits = [
        p.relative_to(ROOT).as_posix()
        for p in candidates
        if _FORBIDDEN_PATHS.search(p.read_text(encoding="utf-8", errors="ignore"))
    ]
    assert hits == []


# Item 3: whatever title comes in, the MR is created as a Draft.
@pytest.mark.parametrize(
    "title",
    ["Add a thing", "draft: Add a thing", "DRAFT :  Add a thing", "Draft: Draft: Add a thing"],
)
def test_an_mr_title_always_ends_up_with_exactly_one_draft_prefix(title):
    assert normalise_mr_title(title) == "Draft: Add a thing"


def test_a_title_cannot_be_empty_or_only_a_prefix():
    for title in ("", "   ", "Draft:", "draft:  draft: "):
        with pytest.raises(GitLabIntegrationError) as exc:
            normalise_mr_title(title)
        assert exc.value.category is FailureCategory.INVALID_INPUT
