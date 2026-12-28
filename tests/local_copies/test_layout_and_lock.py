"""Folder naming, confined deletion and the copy lock (LC-06, LC-52 rules, NFR-LC-4, NFR-LC-9)."""

from __future__ import annotations

import multiprocessing
import os
import sys
import time
from pathlib import Path

import pytest

from gtaf_factory.orchestrator.local_copies.layout import (
    CopyLayout,
    UnsafePathError,
    confined_rmtree,
    confined_unlink,
    copy_folder_name,
    dir_size,
    format_size,
)
from gtaf_factory.orchestrator.local_copies.lock import CopyBusyError, CopyLock, read_holder

# ----- layout ---------------------------------------------------------------------------------


def test_folder_name_is_readable_and_stable() -> None:
    name = copy_folder_name("https://gitlab.com", "Group/Sub Group/My App", "feature/x")
    assert name.startswith("group-sub-group-my-app--feature-x-")
    assert name == copy_folder_name("https://gitlab.com/", "Group/Sub Group/My App", "feature/x")
    assert len(name.rsplit("-", 1)[1]) == 8


def test_folder_name_differs_per_repository_branch_and_server() -> None:
    names = {
        copy_folder_name("https://gitlab.com", "a/b", "main"),
        copy_folder_name("https://gitlab.com", "a/b", "develop"),
        copy_folder_name("https://gitlab.com", "a/c", "main"),
        copy_folder_name("https://gitlab.example.com", "a/b", "main"),
        # slugs collide, hashes must not
        copy_folder_name("https://gitlab.com", "a-b", "main"),
    }
    assert len(names) == 5


def test_folder_name_is_filesystem_safe_for_hostile_input() -> None:
    name = copy_folder_name("https://x", "../../etc/passwd", "..\\..\\x:y*?")
    assert "/" not in name and "\\" not in name and ".." not in name and ":" not in name


def test_layout_paths(tmp_path: Path) -> None:
    layout = CopyLayout(tmp_path / "copies", "proj--main-0a1b2c3d")
    assert layout.repo == layout.path / "repo"
    assert layout.version_dir("0b7e4d52-9c1a-4a7e-8f3d-1c2b3a4d5e6f").parent == layout.versions_dir
    with pytest.raises(UnsafePathError):
        layout.version_dir("../x")
    layout.ensure()
    workspace = layout.workspace("0b7e4d52-9c1a-4a7e-8f3d-1c2b3a4d5e6f")
    assert workspace.repo_path == layout.path.resolve() / "repo"
    assert workspace.private_dir == layout.path.resolve() / ".private"
    workspace.cleanup()  # keep=True: never deletes a local copy
    assert layout.path.exists()


# ----- confined deletion ----------------------------------------------------------------------


def test_rmtree_removes_a_folder_inside_the_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    target = root / "copy" / "repo"
    (target / ".git" / "objects").mkdir(parents=True)
    pack = target / ".git" / "objects" / "pack.idx"
    pack.write_text("x")
    os.chmod(pack, 0o444)  # git writes read-only object files; Windows refuses to delete them
    confined_rmtree(target, root)
    assert not target.exists() and (root / "copy").exists()


def test_rmtree_refuses_the_root_itself_and_outside_paths(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    for target in (root, outside, root / ".." / "outside"):
        with pytest.raises(UnsafePathError):
            confined_rmtree(target, root)
    assert (outside / "keep.txt").exists() and root.exists()


def test_rmtree_of_a_missing_path_is_fine(tmp_path: Path) -> None:
    confined_rmtree(tmp_path / "root" / "nothing", tmp_path / "root")


def _make_dir_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if sys.platform == "win32":  # a junction needs no privilege
        import subprocess

        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False
        )
        return done.returncode == 0
    return False


def test_rmtree_refuses_a_link_and_never_follows_it(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = root / "copy"
    if not _make_dir_link(link, outside):
        pytest.skip("cannot create a directory link here")
    with pytest.raises(UnsafePathError):
        confined_rmtree(link, root)
    assert (outside / "keep.txt").exists()


def test_unlink_removes_a_file_inside_and_refuses_folders_and_outside(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "d").mkdir(parents=True)
    inside = root / "d" / "f.txt"
    inside.write_text("x")
    confined_unlink(inside, root)
    assert not inside.exists()
    confined_unlink(inside, root)  # already gone
    with pytest.raises(UnsafePathError):
        confined_unlink(root / "d", root)
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    with pytest.raises(UnsafePathError):
        confined_unlink(outside, root)
    with pytest.raises(UnsafePathError):
        confined_unlink(root / ".." / "outside.txt", root)
    assert outside.exists()


def test_dir_size_and_format(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x").write_bytes(b"x" * 1000)
    (tmp_path / "y").write_bytes(b"y" * 24)
    assert dir_size(tmp_path) == 1024
    assert dir_size(tmp_path / "missing") == 0
    assert format_size(1024) == "1.0 KB" and format_size(10) == "10 B"
    assert format_size(5 * 1024**3) == "5.0 GB"


# ----- lock -----------------------------------------------------------------------------------


def test_lock_is_exclusive_even_within_one_process(tmp_path: Path) -> None:
    path = tmp_path / "copy" / ".lock"
    first = CopyLock(path)
    first.acquire({"workflow_id": "wf-1"})
    second = CopyLock(path)
    with pytest.raises(CopyBusyError) as busy:
        second.acquire()
    assert busy.value.holder["workflow_id"] == "wf-1"
    assert "wf-1" in str(busy.value)
    first.release()
    second.acquire()
    second.release()


def test_release_is_idempotent_and_the_lock_works_as_a_context_manager(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    with CopyLock(path) as lock:
        assert lock.held
        with pytest.raises(CopyBusyError):
            CopyLock(path).acquire()
    lock.release()
    with CopyLock(path):
        pass


def test_holder_is_readable_while_the_lock_is_held(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    lock = CopyLock(path)
    lock.acquire({"workflow_id": "wf-9", "host": "box"})
    holder = read_holder(path)
    assert holder is not None
    assert holder["workflow_id"] == "wf-9" and holder["pid"] == os.getpid()
    lock.release()


def test_unreadable_holder_is_none(tmp_path: Path) -> None:
    assert read_holder(tmp_path / "missing") is None
    (tmp_path / "junk").write_bytes(b"\0" * 16 + b"not json")
    assert read_holder(tmp_path / "junk") is None


def _hold(path: str, ready, stop) -> None:  # runs in a child process
    lock = CopyLock(Path(path))
    lock.acquire({"workflow_id": "child-wf"})
    ready.set()
    stop.wait(60)
    lock.release()


def test_a_lock_held_by_another_process_refuses_and_dies_with_it(tmp_path: Path) -> None:
    path = tmp_path / ".lock"
    ctx = multiprocessing.get_context("spawn")
    ready, stop = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_hold, args=(str(path), ready, stop))
    child.start()
    try:
        assert ready.wait(60), "the child never took the lock"
        with pytest.raises(CopyBusyError) as busy:
            CopyLock(path).acquire()
        assert busy.value.holder["workflow_id"] == "child-wf"
        assert busy.value.holder["pid"] == child.pid
        child.kill()  # a crash, not a clean release
        child.join(30)
        deadline = time.monotonic() + 10
        while True:
            try:
                CopyLock(path).acquire()
                break
            except CopyBusyError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.1)
    finally:
        if child.is_alive():
            child.kill()
            child.join(30)
