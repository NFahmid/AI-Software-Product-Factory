"""What the engineering agent changed in a workflow: the data behind the "Files changed" view.

The list of files (path, status, additions, deletions) is stored with every engineering run, so it
is always available offline. The text of each file's diff is not stored for a successful run; it is
fetched on demand from the pushed branch through the same read-only ``GitLabDiffSource`` the
Reviewer uses (the CLI itself holds no GitLab credential), or taken from the patch kept with a
failed run. Nothing here changes anything.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

STATUS_LETTERS = {"added": "A", "modified": "M", "deleted": "D", "renamed": "R"}
_DIFF_HEADER = re.compile(r"^diff --git a/(.+?) b/(.+)$")


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str  # added | modified | deleted | renamed
    additions: int
    deletions: int
    old_path: str | None = None
    binary: bool = False
    patch: str | None = None  # the unified diff of this file; None until it has been fetched
    patch_truncated: bool = False

    @property
    def letter(self) -> str:
        return STATUS_LETTERS.get(self.status, "M")


@dataclass(frozen=True)
class ChangeSet:
    iteration: int | None
    run_id: str | None
    branch: str | None
    commit: str | None
    files: tuple[ChangedFile, ...]

    @property
    def additions(self) -> int:
        return sum(f.additions for f in self.files)

    @property
    def deletions(self) -> int:
        return sum(f.deletions for f in self.files)

    @property
    def has_patches(self) -> bool:
        return any(f.patch is not None for f in self.files)


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def changeset_from_run(content: dict[str, Any]) -> ChangeSet:
    """The files of one engineering run, from what the run stored (no patch text yet)."""
    files = tuple(
        ChangedFile(
            path=str(item.get("path", "")),
            status=str(item.get("status", "modified")),
            additions=_int(item.get("additions")),
            deletions=_int(item.get("deletions")),
            old_path=item.get("old_path") if isinstance(item.get("old_path"), str) else None,
            binary=bool(item.get("is_binary")),
        )
        for item in content.get("diff_files") or []
        if isinstance(item, dict) and item.get("path")
    )
    raw_iteration = content.get("iteration")
    return ChangeSet(
        iteration=raw_iteration if isinstance(raw_iteration, int) else None,
        run_id=str(content["run_id"]) if content.get("run_id") else None,
        branch=str(content["branch"]) if content.get("branch") else None,
        commit=str(content["commit_sha"]) if content.get("commit_sha") else None,
        files=files,
    )


def with_patches(changes: ChangeSet, patches: dict[str, tuple[str, bool]]) -> ChangeSet:
    """The same files with their diff text attached (``path -> (patch, truncated)``)."""
    return replace(
        changes,
        files=tuple(
            replace(f, patch=patches[f.path][0], patch_truncated=patches[f.path][1])
            if f.path in patches
            else f
            for f in changes.files
        ),
    )


def strip_headers(patch: str) -> str:
    """A file's patch from its first ``@@`` hunk on (git's ``diff --git`` / ``index`` / ``---`` /
    ``+++`` lines are noise in a review). A patch without hunks is returned unchanged."""
    lines = patch.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
    return patch if start is None or start == 0 else "\n".join(lines[start:])


def parse_patch(text: str) -> dict[str, tuple[str, bool]]:
    """Split a ``git diff`` into per-file text: ``path -> (hunks, truncated)``.

    The text of a file starts at its first ``@@`` hunk header (the ``index`` / mode lines are noise
    in a review); a binary file has no hunks and is given a one-line note.
    """
    out: dict[str, tuple[str, bool]] = {}
    path: str | None = None
    block: list[str] = []

    def close() -> None:
        if path is None:
            return
        lines = block
        start = next((i for i, line in enumerate(lines) if line.startswith("@@")), None)
        if start is None:
            body = "Binary file or no textual changes."
        else:
            body = "\n".join(lines[start:])
        out[path] = (body, False)

    for line in text.splitlines():
        match = _DIFF_HEADER.match(line)
        if match:
            close()
            path, block = match.group(2), []
        elif path is not None:
            block.append(line)
    close()
    return out


def slice_lines(patch: str, start: int, size: int) -> tuple[str, int]:
    """Lines ``start`` to ``start + size`` of ``patch`` as text, and how many lines remain after."""
    lines = patch.splitlines()
    chunk = lines[start : start + size]
    return "\n".join(chunk), max(0, len(lines) - start - len(chunk))


Fetcher = Callable[[], tuple[dict[str, tuple[str, bool]], str | None]]
