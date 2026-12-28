from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager


def test_create_layout_and_context_cleanup(tmp_path):
    root = tmp_path / "root"
    manager = WorkspaceManager(root)
    with manager.create("wf-1", "run-1") as ws:
        assert ws.path == (root / "wf-1" / "run-1").resolve()
        assert ws.repo_path == ws.path / "repo"
        assert ws.path.is_dir()
        if sys.platform != "win32":
            assert stat.S_IMODE(ws.path.stat().st_mode) == 0o700
    assert not ws.path.exists()
    if sys.platform != "linux":  # on Linux the empty workflow dir stays (Docker Desktop cache)
        assert not (root / "wf-1").exists()  # empty workflow dir removed


def test_default_run_id_is_uuid_hex(tmp_path):
    ws = WorkspaceManager(tmp_path).create("wf")
    assert len(ws.run_id) == 32 and int(ws.run_id, 16) >= 0
    ws.cleanup()


def test_bad_workflow_ids(tmp_path):
    for bad in [
        "",
        "../x",
        "a/b",
        "a\\b",
        ".hidden",
        "-lead",
        "a b",
        "x" * 65,
        "a\x00b",
        "..",
        "é",
        "a\n",
    ]:
        with pytest.raises(GitLabIntegrationError) as exc:
            WorkspaceManager(tmp_path).create(bad)
        assert exc.value.category is FailureCategory.INVALID_INPUT


def test_bad_run_id(tmp_path):
    with pytest.raises(GitLabIntegrationError):
        WorkspaceManager(tmp_path).create("wf", "../../etc")


def test_duplicate_run_rejected(tmp_path):
    manager = WorkspaceManager(tmp_path)
    ws = manager.create("wf", "r")
    with pytest.raises(GitLabIntegrationError) as exc:
        manager.create("wf", "r")
    assert exc.value.category is FailureCategory.INVALID_INPUT
    ws.cleanup()


def test_cleanup_idempotent(tmp_path):
    ws = WorkspaceManager(tmp_path).create("wf")
    (ws.path / "f.txt").write_text("x")
    ws.cleanup()
    ws.cleanup()
    assert not ws.path.exists()


def test_cleanup_on_exception(tmp_path):
    with pytest.raises(RuntimeError):
        with WorkspaceManager(tmp_path).create("wf") as ws:
            (ws.path / "f.txt").write_text("x")
            raise RuntimeError("boom")
    assert not ws.path.exists()


def test_keep_flag_preserves(tmp_path):
    with WorkspaceManager(tmp_path).create("wf", keep=True) as ws:
        pass
    assert ws.path.exists()


def test_cleanup_removes_readonly_files(tmp_path):
    ws = WorkspaceManager(tmp_path).create("wf")
    f = ws.path / "ro.txt"
    f.write_text("x")
    os.chmod(f, stat.S_IREAD)
    ws.cleanup()
    assert not ws.path.exists()


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if sys.platform == "win32":  # directory junction: no admin rights needed
        import subprocess

        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
        )
        if done.returncode == 0:
            return
    pytest.skip("cannot create symlinks/junctions on this platform/user")


def test_symlink_escape_rejected(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink_or_skip(root / "wf", outside)
    with pytest.raises(GitLabIntegrationError) as exc:
        WorkspaceManager(root).create("wf")
    assert exc.value.category is FailureCategory.POLICY_VIOLATION
    assert list(outside.iterdir()) == []


def test_cleanup_never_deletes_outside_root(tmp_path):
    root = tmp_path / "root"
    manager = WorkspaceManager(root)
    ws = manager.create("wf", "r")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    # Swap the workspace directory for a symlink to somewhere outside the root.
    import shutil

    shutil.rmtree(ws.path)
    _symlink_or_skip(ws.path, victim)
    with pytest.raises(GitLabIntegrationError) as exc:
        ws.cleanup()
    assert exc.value.category is FailureCategory.POLICY_VIOLATION
    assert (victim / "keep.txt").exists()
