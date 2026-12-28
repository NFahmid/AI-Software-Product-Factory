"""Read-only change detection for a git workspace.

A snapshot (path -> fingerprint of status and content) is taken before and after the
run, so files that were already dirty beforehand are not reported as changes unless
the run touched them again. Only ``git rev-parse`` and ``git status`` are used, with
optional locks off so the index is not even refreshed: nothing is committed or written.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.integrations.opencode.env import build_env

GIT_TIMEOUT_SECONDS = 30
_MAX_HASHED_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshot:
    """``files`` is ``None`` when change detection is unavailable (see ``reason``)."""

    files: dict[str, str] | None = field(default=None)
    reason: str | None = None


def snapshot_workspace(workspace: Path) -> WorkspaceSnapshot:
    """Fingerprint every modified, staged, deleted or untracked file in ``workspace``."""
    env = {**build_env(), "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        top = _git(["rev-parse", "--show-toplevel"], workspace, env)
        if top.returncode != 0:
            return WorkspaceSnapshot(reason="workspace is not a git repository")
        if not os.path.samefile(top.stdout.decode("utf-8", "replace").strip(), workspace):
            return WorkspaceSnapshot(reason="workspace is not the root of a git repository")
        status = _git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], workspace, env)
    except (OSError, subprocess.SubprocessError) as exc:
        return WorkspaceSnapshot(reason=f"git unavailable: {type(exc).__name__}")
    if status.returncode != 0:
        return WorkspaceSnapshot(reason="git status failed")
    return WorkspaceSnapshot(files=_fingerprints(status.stdout, workspace))


def changed_files(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> list[str] | None:
    """Sorted paths that differ between the snapshots; ``None`` if either is unavailable."""
    if before.files is None or after.files is None:
        return None
    paths = before.files.keys() | after.files.keys()
    return sorted(p for p in paths if before.files.get(p) != after.files.get(p))


def _git(args: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )


def _fingerprints(raw: bytes, workspace: Path) -> dict[str, str]:
    tokens = raw.decode("utf-8", "replace").split("\0")
    result: dict[str, str] = {}
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        result[path] = f"{code}:{_content_id(workspace / path)}"
        if "R" in code or "C" in code:  # the next token is the rename/copy origin
            if index < len(tokens) and tokens[index]:
                result[tokens[index]] = f"{code}:origin"
            index += 1
    return result


def _content_id(path: Path) -> str:
    try:
        if not path.is_file():
            return "absent"
        size = path.stat().st_size
        if size > _MAX_HASHED_BYTES:
            return f"size={size},mtime={path.stat().st_mtime_ns}"
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "unreadable"
