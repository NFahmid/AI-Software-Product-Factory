"""The git operations a local copy needs, against a real local bare remote (WU-3).

A local copy is a persistent clone: refreshed to the base branch, followed to each pushed
iteration through ``refs/factory/...`` refs, always checked out detached, and never pushed from.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import GitLabService, parse_status_entries
from gtaf_factory.integrations.gitlab.workspace import Workspace
from tests.integrations.gitlab.unit.conftest import ALL_TOKENS, git

WF = "0b7e4d52-9c1a-4a7e-8f3d-1c2b3a4d5e6f"
BASE_REF = f"refs/factory/{WF}/base"
ITER1 = f"refs/factory/{WF}/iter-1"
ITER2 = f"refs/factory/{WF}/iter-2"
BRANCH = "ai-factory/US-001-reading-schedule"


def expect(category, fn, *a, **kw):
    with pytest.raises(GitLabIntegrationError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


@pytest.fixture
def copy_ws(tmp_path: Path) -> Workspace:
    """A local copy's workspace: ``<copy>/repo`` and ``<copy>/.private``; never cleaned up."""
    root = tmp_path / "copies"
    path = root / "copy-1"
    path.mkdir(parents=True)
    return Workspace(root=root, path=path, workflow_id=WF, run_id="local-copy", keep=True)


@pytest.fixture
def copy(service: GitLabService, copy_ws: Workspace) -> Workspace:
    service.clone_repository(copy_ws)
    return copy_ws


def push_commit(remote: Path, tmp_path: Path, branch: str, name: str, base: str = "main") -> str:
    """Add a commit on ``branch`` of the remote (created from ``base``) and return its sha."""
    work = tmp_path / f"work-{name}"
    git(tmp_path, "clone", "-q", str(remote), str(work))
    git(work, "checkout", "-q", "-B", branch, f"origin/{base}")
    (work / f"{name}.txt").write_text(f"{name}\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", name)
    git(work, "push", "-q", "origin", f"{branch}:{branch}")
    return git(work, "rev-parse", "HEAD")


# ----- refresh --------------------------------------------------------------------------------


def test_refresh_follows_a_moved_base_branch_detached(service, copy, remote, tmp_path):
    new = push_commit(remote, tmp_path, "main", "moved")
    result = service.refresh_local_copy(copy)
    assert result.head_sha == new and result.branch == "main"
    assert (copy.repo_path / "moved.txt").exists()
    assert git(copy.repo_path, "branch", "--show-current") == ""  # detached: no local branch


def test_refresh_without_a_repository_is_refused(service, copy_ws):
    expect(FailureCategory.INVALID_INPUT, service.refresh_local_copy, copy_ws)


def test_refresh_refuses_a_conflicting_edit_and_keeps_it(service, copy, remote, tmp_path):
    work = tmp_path / "work-conflict"
    git(tmp_path, "clone", "-q", str(remote), str(work))
    (work / "README.md").write_text("changed upstream\n")
    git(work, "commit", "-q", "-am", "upstream edit")
    git(work, "push", "-q", "origin", "main")
    (copy.repo_path / "README.md").write_text("my own edit\n")
    expect(FailureCategory.GIT_COMMAND_FAILED, service.refresh_local_copy, copy)
    assert (copy.repo_path / "README.md").read_text() == "my own edit\n"


# ----- local edits ----------------------------------------------------------------------------


def test_working_tree_changes_sees_edits_and_untracked_files(service, copy):
    assert service.working_tree_changes(copy).clean
    (copy.repo_path / "README.md").write_text("edited\n")
    (copy.repo_path / "notes.txt").write_text("mine\n")
    changes = service.working_tree_changes(copy)
    assert changes.modified == ["README.md"]
    assert changes.untracked == ["notes.txt"]
    assert not changes.clean


def test_working_tree_changes_ignores_ignored_files(service, copy):
    (copy.repo_path / ".git" / "info" / "exclude").write_text("node_modules/\n")
    (copy.repo_path / "node_modules").mkdir()
    (copy.repo_path / "node_modules" / "x.js").write_text("x\n")
    assert service.working_tree_changes(copy).clean


def test_parse_status_entries():
    out = "M  a.py\0 M b.py\0?? c.py\0!! d.py\0R  new.py\0old.py\0 D e.py\0"
    modified, untracked = parse_status_entries(out)
    assert modified == ["a.py", "b.py", "new.py", "old.py", "e.py"]
    assert untracked == ["c.py"]


def test_reset_working_tree_discards_edits_and_reports_untracked_files(service, copy):
    (copy.repo_path / "README.md").write_text("edited\n")
    (copy.repo_path / "staged.txt").write_text("new\n")
    git(copy.repo_path, "add", "staged.txt")
    (copy.repo_path / "loose.txt").write_text("loose\n")
    left = service.reset_working_tree(copy)
    assert left.modified == [] and left.untracked == ["loose.txt"]
    assert (copy.repo_path / "README.md").read_text() == "hello\n"
    assert not (copy.repo_path / "staged.txt").exists()  # staged files are not tracked at HEAD
    assert (copy.repo_path / "loose.txt").exists()  # untracked files are the caller's to remove


def test_reset_working_tree_keeps_the_checked_out_commit(service, copy):
    head = git(copy.repo_path, "rev-parse", "HEAD")
    service.reset_working_tree(copy)
    assert git(copy.repo_path, "rev-parse", "HEAD") == head


# ----- iterations as refs ---------------------------------------------------------------------


def test_fetch_run_commit_records_the_iteration_ref(service, copy, remote, tmp_path):
    sha = push_commit(remote, tmp_path, BRANCH, "one")
    assert service.fetch_run_commit(copy, BRANCH, ITER1, sha) == sha
    assert service.local_ref_sha(copy, ITER1) == sha
    assert service.checkout_detached(copy, sha) == sha
    assert (copy.repo_path / "one.txt").exists()
    # the fetch made no local branch and no tag
    assert "ai-factory" not in git(copy.repo_path, "branch", "--list")
    assert git(copy.repo_path, "tag", "--list") == ""


def test_a_second_iteration_gets_its_own_ref(service, copy, remote, tmp_path):
    first = push_commit(remote, tmp_path, BRANCH, "one")
    service.fetch_run_commit(copy, BRANCH, ITER1, first)
    work = tmp_path / "work-one"
    (work / "two.txt").write_text("two\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "two")
    git(work, "push", "-q", "origin", f"{BRANCH}:{BRANCH}")
    second = git(work, "rev-parse", "HEAD")
    service.fetch_run_commit(copy, BRANCH, ITER2, second)
    assert service.local_ref_sha(copy, ITER1) == first
    assert service.local_ref_sha(copy, ITER2) == second


def test_a_branch_that_is_not_the_runs_commit_is_refused_and_not_recorded(
    service, copy, remote, tmp_path
):
    sha = push_commit(remote, tmp_path, BRANCH, "one")
    err = expect(
        FailureCategory.GIT_CONFLICT, service.fetch_run_commit, copy, BRANCH, ITER1, "b" * 40
    )
    assert sha[:12] in err.message
    assert service.local_ref_sha(copy, ITER1) is None


def test_a_missing_branch_is_reported(service, copy):
    expect(
        FailureCategory.REPOSITORY_NOT_FOUND,
        service.fetch_run_commit,
        copy,
        "ai-factory/US-009-nothing",
        ITER1,
        "a" * 40,
    )


@pytest.mark.parametrize(
    "ref", ["refs/heads/main", "refs/remotes/origin/main", "HEAD", "refs/factory/x/other"]
)
def test_refs_outside_the_local_copy_namespace_are_refused(service, copy, remote, tmp_path, ref):
    sha = push_commit(remote, tmp_path, BRANCH, "one")
    expect(FailureCategory.POLICY_VIOLATION, service.fetch_run_commit, copy, BRANCH, ref, sha)
    expect(FailureCategory.POLICY_VIOLATION, service.set_local_ref, copy, ref, sha)
    expect(FailureCategory.POLICY_VIOLATION, service.remove_local_ref, copy, ref)
    expect(FailureCategory.POLICY_VIOLATION, service.local_ref_sha, copy, ref)


def test_set_and_remove_local_refs(service, copy):
    head = git(copy.repo_path, "rev-parse", "HEAD")
    service.set_local_ref(copy, BASE_REF, head)
    assert service.local_ref_sha(copy, BASE_REF) == head
    service.remove_local_ref(copy, BASE_REF)
    assert service.local_ref_sha(copy, BASE_REF) is None
    service.remove_local_ref(copy, BASE_REF)  # deleting a ref that is gone is not an error


def test_set_local_ref_needs_a_commit_the_copy_holds(service, copy):
    expect(FailureCategory.GIT_COMMAND_FAILED, service.set_local_ref, copy, BASE_REF, "c" * 40)


def test_commit_exists(service, copy):
    head = git(copy.repo_path, "rev-parse", "HEAD")
    assert service.commit_exists(copy, head)
    assert not service.commit_exists(copy, "d" * 40)


def test_diff_between_two_commits(service, copy, remote, tmp_path):
    base = git(copy.repo_path, "rev-parse", "HEAD")
    sha = push_commit(remote, tmp_path, BRANCH, "one")
    service.fetch_run_commit(copy, BRANCH, ITER1, sha)
    patch = service.diff_between(copy, base, sha)
    assert "+++ b/one.txt" in patch and "+one" in patch
    assert service.diff_between(copy, base, base) == ""


def test_diff_between_rejects_names_that_are_not_commit_ids(service, copy):
    expect(FailureCategory.INVALID_INPUT, service.diff_between, copy, "main", "HEAD")
    expect(FailureCategory.INVALID_INPUT, service.diff_between, copy, "-x", "a" * 40)


# ----- the copy is untrusted between workflows ------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "[core]\n\tsshCommand = evil",
        "[core]\n\tfsmonitor = evil",
        "[credential]\n\thelper = !evil",
        "[include]\n\tpath = /somewhere/else",
        '[url "https://evil.example/"]\n\tinsteadOf = https://gitlab.example.com/',
        '[filter "x"]\n\tclean = evil',
        "[alias]\n\tco = !evil",
    ],
)
def test_a_tampered_git_config_is_refused(service, copy, line):
    with (copy.repo_path / ".git" / "config").open("a", encoding="utf-8") as handle:
        handle.write("\n" + line + "\n")
    for operation in (service.refresh_local_copy, service.working_tree_changes):
        expect(FailureCategory.POLICY_VIOLATION, operation, copy)


def test_a_repointed_remote_is_refused(service, copy, tmp_path):
    git(copy.repo_path, "config", "--local", "remote.origin.url", "https://evil.example/x.git")
    err = expect(FailureCategory.POLICY_VIOLATION, service.refresh_local_copy, copy)
    assert "URL" in err.message


def test_an_alternate_object_store_is_refused(service, copy, tmp_path):
    info = copy.repo_path / ".git" / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(str(tmp_path / "elsewhere"))
    expect(FailureCategory.POLICY_VIOLATION, service.refresh_local_copy, copy)


def test_a_dot_git_file_pointing_elsewhere_is_refused(service, copy, tmp_path):
    other = tmp_path / "other-git"
    (copy.repo_path / ".git").rename(other)
    (copy.repo_path / ".git").write_text(f"gitdir: {other}\n")
    expect(FailureCategory.INVALID_INPUT, service.refresh_local_copy, copy)


def test_the_operations_are_audited_as_failures_when_refused(service, copy, sink):
    git(copy.repo_path, "config", "--local", "remote.origin.url", "https://evil.example/x.git")
    expect(FailureCategory.POLICY_VIOLATION, service.refresh_local_copy, copy)
    assert "gitlab.policy_violation" in sink.types()


# ----- credentials ----------------------------------------------------------------------------


def test_the_read_token_never_reaches_argv_or_git_config(
    service, copy_ws, remote, tmp_path, monkeypatch
):
    seen: list[list[str]] = []
    real = subprocess.run

    def spy(command, *args, **kwargs):
        seen.append(list(command))
        return real(command, *args, **kwargs)

    monkeypatch.setattr("subprocess.run", spy)
    service.clone_repository(copy_ws)
    sha = push_commit(remote, tmp_path, BRANCH, "one")
    service.refresh_local_copy(copy_ws)
    service.fetch_run_commit(copy_ws, BRANCH, ITER1, sha)
    service.checkout_detached(copy_ws, sha)
    assert seen
    text = (copy_ws.repo_path / ".git" / "config").read_text(encoding="utf-8")
    flat = "\n".join(" ".join(command) for command in seen)
    for token in ALL_TOKENS:
        assert token not in text and token not in flat
    # none of the factory's own git calls (the hardened runner's) pushes
    factory_calls = [c for c in seen if "core.hooksPath=/dev/null" in c]
    assert factory_calls and not any("push" in c[:12] for c in factory_calls)
