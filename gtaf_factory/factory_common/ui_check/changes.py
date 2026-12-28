"""What a change touched: files, their added lines, and their text before and after.

Standard library only (see ``classes``). Read from ``git`` in a checkout: the host gate compares the
pushed branch with the base commit, the Engineer's self-check compares the working tree (committed
or not, plus new untracked files) with the same base commit.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
MAX_FILE_BYTES = 400_000


@dataclass
class ChangedFile:
    path: str
    status: str  # "added" | "modified" | "deleted"
    #: new line number -> text, for every added or changed line
    added: dict[int, str] = field(default_factory=dict)
    text: str | None = None
    base_text: str | None = None


def parse_unified_diff(diff: str) -> list[ChangedFile]:
    """Files and their added lines from ``git diff -U0`` output (renames as delete + add)."""
    files: list[ChangedFile] = []
    current: ChangedFile | None = None
    line_no = 0
    for raw in diff.splitlines():
        if raw.startswith("diff --git "):
            current = None
            continue
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            if target == "/dev/null":
                current = None
                continue
            path = target[2:] if target.startswith("b/") else target
            current = ChangedFile(path=path.strip('"'), status="modified")
            files.append(current)
            continue
        if raw.startswith("--- "):
            continue
        if current is None:
            continue
        match = _HUNK.match(raw)
        if match:
            line_no = int(match.group(1))
            continue
        if raw.startswith("+"):
            current.added[line_no] = raw[1:]
            line_no += 1
        elif raw.startswith(" "):
            line_no += 1
    return files


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.quotepath=off", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {result.stderr.strip()[:300]}")
    return result.stdout


def _read(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def collect_changes(repo: Path, base: str, *, include_worktree: bool = True) -> list[ChangedFile]:
    """Every file changed between ``base`` and the working tree (or ``HEAD``), with texts.

    ``include_worktree`` compares the working tree (uncommitted edits and untracked, non-ignored
    files count); otherwise ``HEAD`` is compared, which is what a pushed branch holds.
    """
    repo = repo.resolve()
    target = [] if include_worktree else ["HEAD"]
    diff = _git(repo, "diff", "--no-color", "--no-ext-diff", "--no-renames", "-U0", base, *target)
    files = parse_unified_diff(diff)
    known = {f.path for f in files}
    status = _git(repo, "diff", "--no-renames", "--name-status", base, *target)
    added = set()
    deleted = set()
    for line in status.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].startswith("A"):
            added.add(parts[1])
        elif len(parts) >= 2 and parts[0].startswith("D"):
            deleted.add(parts[1])
    if include_worktree:
        untracked = _git(repo, "ls-files", "--others", "--exclude-standard")
        for path in untracked.splitlines():
            if path and path not in known:
                text = _read(repo / path)
                lines = (text or "").splitlines()
                files.append(
                    ChangedFile(
                        path=path,
                        status="added",
                        added={i + 1: ln for i, ln in enumerate(lines)},
                    )
                )
                added.add(path)
    for path in deleted:
        if path not in known:
            files.append(ChangedFile(path=path, status="deleted"))
    for changed in files:
        if changed.path in added:
            changed.status = "added"
        elif changed.path in deleted:
            changed.status = "deleted"
        if changed.status != "deleted":
            if include_worktree:
                changed.text = _read(repo / changed.path)
            else:
                changed.text = _show(repo, "HEAD", changed.path)
        if changed.status != "added":
            changed.base_text = _show(repo, base, changed.path)
    return files


def _show(repo: Path, rev: str, path: str) -> str | None:
    try:
        text = _git(repo, "show", f"{rev}:{path}")
    except (RuntimeError, subprocess.TimeoutExpired):
        return None
    return text if len(text) <= MAX_FILE_BYTES else None


__all__ = ["ChangedFile", "collect_changes", "parse_unified_diff"]
