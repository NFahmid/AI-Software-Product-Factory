"""The checks that keep the local copy root safe (LC-02, LC-03, NFR-LC-3)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from gtaf_factory.orchestrator.local_copies.config import (
    check_local_copy_root,
    factory_dir,
    resolve_local_copy_root,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def factory(tmp_path: Path) -> Path:
    root = tmp_path / "factory"
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".gitignore").write_text("local_copies/\n")
    (root / "policies").mkdir()
    return root


def check(factory: Path, root: Path, workspaces: Path, policies: Path | None = None) -> str | None:
    return check_local_copy_root(
        root, workspaces, policies or factory / "policies", factory=factory
    )


def test_valid_default_passes(factory: Path, tmp_path: Path) -> None:
    assert check(factory, factory / "local_copies", tmp_path / "ws") is None


def test_root_equal_to_the_factory_folder_is_refused(factory: Path, tmp_path: Path) -> None:
    assert "factory folder itself" in (check(factory, factory, tmp_path / "ws") or "")


def test_root_containing_the_factory_folder_is_refused(factory: Path, tmp_path: Path) -> None:
    assert "contains the factory folder" in (check(factory, tmp_path, tmp_path / "ws") or "")


def test_root_overlapping_the_workspace_root_is_refused(factory: Path) -> None:
    workspaces = factory / "local_copies" / "ws"
    assert "FACTORY_WORKSPACE_ROOT" in (check(factory, factory / "local_copies", workspaces) or "")
    inner = factory / "local_copies" / "deeper"
    assert "FACTORY_WORKSPACE_ROOT" in (check(factory, inner, factory / "local_copies") or "")


def test_root_overlapping_the_policy_directory_is_refused(factory: Path, tmp_path: Path) -> None:
    nested = factory / "policies" / "copies"
    assert "policy directory" in (check(factory, nested, tmp_path / "ws") or "")
    policies = factory / "local_copies" / "p"
    assert "policy directory" in (
        check(factory, factory / "local_copies", tmp_path / "ws", policies) or ""
    )


def test_not_ignored_by_git_is_refused(factory: Path, tmp_path: Path) -> None:
    reason = check(factory, factory / "copies_not_ignored", tmp_path / "ws")
    assert reason is not None and "not in .gitignore" in reason


def test_outside_the_factory_needs_no_gitignore_entry(factory: Path, tmp_path: Path) -> None:
    assert check(factory, tmp_path / "elsewhere" / "copies", tmp_path / "ws") is None


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs elevation on Windows")
def test_symlinked_root_is_refused(factory: Path, tmp_path: Path) -> None:
    target = tmp_path / "real"
    target.mkdir()
    link = factory / "local_copies"
    os.symlink(target, link)
    assert "symbolic link" in (check(factory, link, tmp_path / "ws") or "")


def test_relative_setting_resolves_against_the_factory_folder(tmp_path: Path) -> None:
    assert resolve_local_copy_root("local_copies", tmp_path) == tmp_path / "local_copies"
    assert resolve_local_copy_root("", tmp_path) == tmp_path / "local_copies"
    absolute = tmp_path / "abs"
    assert resolve_local_copy_root(str(absolute), Path("/elsewhere")) == absolute


def test_the_default_root_is_ignored_by_this_repository() -> None:
    """LC-03: ``local_copies/`` must be invisible to git in the real factory folder."""
    done = subprocess.run(
        ["git", "check-ignore", "-q", "--", "local_copies/x"],
        cwd=factory_dir(),
        capture_output=True,
        check=False,
    )
    assert done.returncode == 0


def test_tools_exclude_the_folder() -> None:
    text = (factory_dir() / "pyproject.toml").read_text(encoding="utf-8")
    assert text.count("local_copies") >= 3  # pytest, ruff, mypy
    assert "local_copies" in (factory_dir() / ".dockerignore").read_text(encoding="utf-8")
