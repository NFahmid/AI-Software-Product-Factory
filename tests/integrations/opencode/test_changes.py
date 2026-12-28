from __future__ import annotations

import subprocess
from pathlib import Path

from gtaf_factory.integrations.opencode.changes import changed_files, snapshot_workspace
from tests.integrations.opencode.conftest import git, init_repo


def _diff(workspace: Path, mutate) -> list[str] | None:  # type: ignore[no-untyped-def]
    before = snapshot_workspace(workspace)
    mutate()
    return changed_files(before, snapshot_workspace(workspace))


def test_untracked_modified_and_deleted_files_are_detected(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    (repo / "keep.txt").write_text("1")
    (repo / "gone.txt").write_text("1")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "files")

    def mutate() -> None:
        (repo / "keep.txt").write_text("2")
        (repo / "gone.txt").unlink()
        (repo / "new.txt").write_text("n")
        (repo / "sub").mkdir()
        (repo / "sub" / "deep.txt").write_text("d")

    assert _diff(repo, mutate) == ["gone.txt", "keep.txt", "new.txt", "sub/deep.txt"]


def test_unchanged_workspace_has_no_changes(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    assert _diff(repo, lambda: None) == []


def test_preexisting_dirty_file_only_counts_when_touched_again(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    (repo / "dirty.txt").write_text("a")
    assert _diff(repo, lambda: None) == []
    assert _diff(repo, lambda: (repo / "dirty.txt").write_text("b")) == ["dirty.txt"]


def test_detection_is_read_only(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    (repo / "x.txt").write_text("x")
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    snapshot_workspace(repo)
    after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert head == after
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout
    assert status.strip() == "?? x.txt"  # nothing staged or committed


def test_non_git_directory_is_unavailable(tmp_path: Path) -> None:
    snap = snapshot_workspace(tmp_path)
    assert snap.files is None and "not a git repository" in (snap.reason or "")
    assert changed_files(snap, snap) is None


def test_renames_are_reported(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "r")
    (repo / "old.txt").write_text("content")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "old")

    def mutate() -> None:
        git(repo, "mv", "old.txt", "new.txt")

    assert _diff(repo, mutate) == ["new.txt", "old.txt"]
