"""``GitLabWorkspaceProvider`` against the real GitLab integration service and real git (a local
bare remote): a fresh checkout of exactly the commit an engineering run recorded.

Read-only: nothing is pushed, committed or created, the workspace is gone afterwards, and a
branch that is not at the run's commit is refused before anything is cloned.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.orchestrator.ci import gitlab_workspace
from gtaf_factory.orchestrator.ci.gitlab_workspace import (
    GitLabWorkspaceProvider,
    WorkspaceUnavailableError,
)
from tests.engineering.conftest import Recorder
from tests.engineering.run_support import BRANCH, RunEnv, git, heads, make_run_env
from tests.review_loop.test_gitlab_diff import engineering_run, push_feature_commit

READ_ONLY_CALLS = {
    "verify_repository",
    "get_remote_ref_sha",
    "clone_repository",
    "checkout_base_branch",
    "create_feature_branch",
}


@pytest.fixture()
def world(tmp_path: Path, db: Session):
    env: RunEnv = make_run_env(tmp_path, db)
    calls: list[str] = []
    provider = GitLabWorkspaceProvider(
        Recorder(env.deps.gitlab, calls, "gitlab"),  # type: ignore[arg-type]
        env.deps.workspaces,
        db,
    )
    head = push_feature_commit(env.bare, tmp_path, {"feature.txt": "pushed\n"}, "one")
    return env, provider, calls, head, tmp_path


def run_for(env: RunEnv, head: str, **overrides: Any):
    return engineering_run(env, commit_sha=head, **overrides)


def test_it_yields_a_checkout_of_exactly_the_recorded_commit(world) -> None:
    env, provider, _calls, head, _tmp = world
    run = run_for(env, head)

    with provider.open(env.workflow_id, run) as repo:
        assert git(repo, "rev-parse", "HEAD") == head
        assert (repo / "feature.txt").read_text(encoding="utf-8") == "pushed\n"
        assert repo.is_dir()

    assert not repo.exists()  # the workspace is removed on exit


def test_it_only_reads_and_leaves_the_remote_untouched(world) -> None:
    env, provider, calls, head, _tmp = world
    before = heads(env.bare)

    with provider.open(env.workflow_id, run_for(env, head)):
        pass

    assert heads(env.bare) == before
    assert calls
    assert {c.removeprefix("gitlab.") for c in calls} <= READ_ONLY_CALLS


def test_a_run_on_its_own_branch_is_checked_out_from_that_branch(world) -> None:
    """The usual name is someone else's branch here, so CI must not touch it."""
    env, provider, _calls, head, tmp = world
    own = f"{BRANCH}-{str(env.workflow_id)[:8]}"
    git(env.bare, "branch", own, head)
    push_feature_commit(env.bare, tmp, {"theirs.txt": "other work"}, "theirs")

    with provider.open(env.workflow_id, run_for(env, head, branch=own)) as repo:
        assert git(repo, "branch", "--show-current") == own
        assert git(repo, "rev-parse", "HEAD") == head
        assert not (repo / "theirs.txt").exists()


def test_a_branch_that_moved_is_refused_before_cloning(world) -> None:
    env, provider, calls, head, tmp = world
    stale = run_for(env, head)
    push_feature_commit(env.bare, tmp, {"extra.txt": "later\n"}, "later")
    calls.clear()

    with pytest.raises(WorkspaceUnavailableError, match="not the engineering run's commit"):
        with provider.open(env.workflow_id, stale):
            pytest.fail("a checkout of unknown provenance must not be handed out")

    assert "gitlab.clone_repository" not in calls


def test_a_branch_that_is_not_on_the_remote_is_refused(world) -> None:
    env, provider, _calls, head, _tmp = world
    run = run_for(env, head, branch="ai-factory/US-999-not-pushed")

    with pytest.raises(WorkspaceUnavailableError):
        with provider.open(env.workflow_id, run):
            pytest.fail("no checkout should be handed out")


@pytest.mark.parametrize("missing", ["branch", "commit_sha", "story_id"])
def test_a_run_that_records_no_branch_commit_or_story_has_nothing_to_check_out(
    world, missing: str
) -> None:
    env, provider, _calls, head, _tmp = world
    run = run_for(env, head)
    content = {k: v for k, v in run.content.items() if k != missing}
    run.content = content

    with pytest.raises(WorkspaceUnavailableError, match=missing):
        with provider.open(env.workflow_id, run):
            pytest.fail("no checkout should be handed out")


def test_the_module_has_no_write_capability() -> None:
    """No push, commit, merge-request or approval call, and no token handling, in the module."""
    source = Path(gitlab_workspace.__file__).read_text(encoding="utf-8")
    called = {
        node.func.attr
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not {c for c in called if "push" in c or "commit" in c or "merge" in c or "approve" in c}
    assert "token" not in source.lower().replace("no token", "")
