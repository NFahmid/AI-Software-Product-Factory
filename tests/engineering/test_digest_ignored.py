"""What git ignores is not part of the change, so an ignored build file cannot fail a run.

Seen on two runs on a school app: the agent ran ``npx tsc --noEmit``, which writes
``frontend/tsconfig.tsbuildinfo`` (a file that project's ``.gitignore`` lists). The harness reported
only the files ``git status`` shows, the workspace digest also counted the ignored file, and the run
failed with "the reported changed files disagree with git".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from gtaf_factory.engineering.workspace_digest import (
    changed_paths,
    digest_workspace,
    ignored_by_git,
)


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "frontend" / "src").mkdir(parents=True)
    (repo / "frontend" / ".gitignore").write_text("*.tsbuildinfo\n.cache/\n", encoding="utf-8")
    (repo / "frontend" / "src" / "app.ts").write_text("export {}\n", encoding="utf-8")
    (repo / "tracked.log").write_text("kept\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "add", "-f", "tracked.log")  # tracked although a rule matches it
    git(repo, "commit", "-q", "-m", "base")
    return repo


def test_a_build_file_the_project_ignores_is_not_a_change(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    before = digest_workspace(repo)

    (repo / "frontend" / "tsconfig.tsbuildinfo").write_text("{}", encoding="utf-8")
    (repo / "frontend" / ".cache").mkdir()
    (repo / "frontend" / ".cache" / "x.bin").write_text("1", encoding="utf-8")
    (repo / "debug.log").write_text("noise", encoding="utf-8")

    assert changed_paths(before, digest_workspace(repo)) == frozenset()


def test_a_real_change_is_still_a_change(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    before = digest_workspace(repo)

    (repo / "frontend" / "src" / "app.ts").write_text("export const a = 1\n", encoding="utf-8")
    (repo / "frontend" / "src" / "new.ts").write_text("export {}\n", encoding="utf-8")
    (repo / "frontend" / "tsconfig.tsbuildinfo").write_text("{}", encoding="utf-8")

    assert changed_paths(before, digest_workspace(repo)) == {
        "frontend/src/app.ts",
        "frontend/src/new.ts",
    }


def test_a_tracked_file_is_a_change_even_when_a_rule_matches_it(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    before = digest_workspace(repo)

    (repo / "tracked.log").write_text("edited\n", encoding="utf-8")

    assert changed_paths(before, digest_workspace(repo)) == {"tracked.log"}


def test_the_local_excludes_count_as_ignore_rules(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / ".git" / "info" / "exclude").write_text("scratch.txt\n", encoding="utf-8")
    before = digest_workspace(repo)

    (repo / "scratch.txt").write_text("x", encoding="utf-8")

    assert changed_paths(before, digest_workspace(repo)) == frozenset()


def test_ignored_paths_are_listed_collapsed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (repo / "frontend" / "tsconfig.tsbuildinfo").write_text("{}", encoding="utf-8")
    (repo / "frontend" / ".cache").mkdir()
    (repo / "frontend" / ".cache" / "x.bin").write_text("1", encoding="utf-8")

    files, directories = ignored_by_git(repo)

    assert "frontend/tsconfig.tsbuildinfo" in files
    assert "frontend/.cache" in directories


def test_outside_a_git_repository_everything_counts_as_before(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("1", encoding="utf-8")

    assert ignored_by_git(plain) == (frozenset(), frozenset())
    assert set(digest_workspace(plain)) == {"a.txt"}
