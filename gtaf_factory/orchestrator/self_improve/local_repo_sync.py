"""Copy workflow changes into the local repository for evaluation, then restore original state.

Guarantees byte-for-byte restoration of ``local_repo`` (including pre-existing uncommitted edits
and untracked files) via a SHA-256 pre/post manifest and backup directory, executed inside a
``try / finally`` context manager.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".next",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".factory_demo_backups",
    }
)


class LocalRepoSyncError(RuntimeError):
    """Applying or restoring changes in the local target repository failed."""


@dataclass(frozen=True)
class AppliedWorkflowChanges:
    local_repo: Path
    base_sha: str
    head_sha: str
    diff_text: str
    added_files: tuple[str, ...]
    modified_files: tuple[str, ...]
    deleted_files: tuple[str, ...]

    @property
    def changed_files(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys([*self.added_files, *self.modified_files, *self.deleted_files]))


@dataclass(frozen=True)
class RestoreVerification:
    restored_cleanly: bool
    restored_paths: tuple[str, ...]
    mismatches: tuple[str, ...] = field(default_factory=tuple)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_working_tree_hashes(root: Path) -> dict[str, str]:
    """SHA-256 of every non-excluded regular file under ``root``, keyed by POSIX relative path."""
    hashes: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIRS)
        rel_dir = Path(dirpath).relative_to(root)
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            if full.is_symlink() or not full.is_file():
                continue
            rel = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            hashes[rel] = _sha256_file(full)
    return hashes


def _safe_rel_path(raw: str) -> str:
    if "\\" in raw or "\x00" in raw or raw.startswith("/"):
        raise LocalRepoSyncError(f"Unsafe path in workflow diff: {raw!r}")
    norm = posixpath.normpath(raw)
    if norm.startswith("..") or norm == ".":
        raise LocalRepoSyncError(f"Diff path escapes repository root: {raw!r}")
    first = norm.split("/", 1)[0]
    if (
        first in _EXCLUDED_DIRS
        or norm == ".env"
        or (norm.startswith(".env.") and norm != ".env.example")
    ):
        raise LocalRepoSyncError(f"Refusing to overwrite protected local path: {norm!r}")
    return norm


def _git_bytes(bare_or_repo: Path, *args: str) -> bytes:
    done = subprocess.run(  # noqa: S603
        ["git", *args],
        cwd=bare_or_repo,
        capture_output=True,
        check=True,
    )
    return done.stdout


def _git_text(bare_or_repo: Path, *args: str) -> str:
    return _git_bytes(bare_or_repo, *args).decode("utf-8", errors="replace")


class LocalRepoEvaluationSession:
    """Context manager: copies ``base_sha..head_sha`` into ``local_repo``, then restores it."""

    def __init__(
        self,
        *,
        local_repo: Path,
        git_source: Path,
        base_sha: str,
        head_sha: str,
        backup_root: Path,
        workflow_id: str,
        max_diff_bytes: int = 120_000,
    ) -> None:
        self.local_repo = local_repo.resolve()
        self.git_source = git_source.resolve()
        self.base_sha = base_sha
        self.head_sha = head_sha
        self.backup_dir = (backup_root.resolve() / workflow_id).resolve()
        self.max_diff_bytes = max_diff_bytes

        self._pre_hashes: dict[str, str] = {}
        self._pre_existing: dict[str, tuple[bool, int | None]] = {}
        self._created_dirs: list[Path] = []
        self._applied: AppliedWorkflowChanges | None = None
        self.restore_result: RestoreVerification | None = None

    def __enter__(self) -> AppliedWorkflowChanges:
        if not self.local_repo.is_dir():
            raise LocalRepoSyncError(f"Local repository does not exist: {self.local_repo}")
        self._pre_hashes = snapshot_working_tree_hashes(self.local_repo)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        files_backup = self.backup_dir / "files"
        files_backup.mkdir(parents=True, exist_ok=True)

        name_status = _git_text(
            self.git_source, "diff", "--name-status", "--no-renames", self.base_sha, self.head_sha
        )
        added: list[str] = []
        modified: list[str] = []
        deleted: list[str] = []

        for raw_line in name_status.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split("\t", 1)
            if len(parts) != 2:
                continue
            status, raw_path = parts[0].strip(), parts[1].strip()
            rel = _safe_rel_path(raw_path)
            if status.startswith("A"):
                added.append(rel)
            elif status.startswith("D"):
                deleted.append(rel)
            else:
                modified.append(rel)

        touched = list(dict.fromkeys([*added, *modified, *deleted]))
        for rel in touched:
            dest = self.local_repo / rel
            existed = dest.exists()
            mode = dest.stat().st_mode if existed else None
            self._pre_existing[rel] = (existed, mode)
            if existed and dest.is_file():
                bkp = files_backup / rel
                bkp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, bkp)

        (self.backup_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "local_repo": str(self.local_repo),
                    "base_sha": self.base_sha,
                    "head_sha": self.head_sha,
                    "touched": touched,
                    "pre_existing": {k: v[0] for k, v in self._pre_existing.items()},
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        try:
            for rel in [*added, *modified]:
                dest = self.local_repo / rel
                self._ensure_parent_dirs(dest.parent)
                blob = _git_bytes(self.git_source, "show", f"{self.head_sha}:{rel}")
                dest.write_bytes(blob)

            for rel in deleted:
                dest = self.local_repo / rel
                if dest.exists() and dest.is_file():
                    dest.unlink()

            raw_diff = _git_text(self.git_source, "diff", self.base_sha, self.head_sha)
            if len(raw_diff.encode("utf-8")) > self.max_diff_bytes:
                raw_diff = (
                    raw_diff.encode("utf-8")[: self.max_diff_bytes].decode("utf-8", errors="ignore")
                    + "\n... [diff truncated to budget] ...\n"
                )

            self._applied = AppliedWorkflowChanges(
                local_repo=self.local_repo,
                base_sha=self.base_sha,
                head_sha=self.head_sha,
                diff_text=raw_diff,
                added_files=tuple(added),
                modified_files=tuple(modified),
                deleted_files=tuple(deleted),
            )
            return self._applied
        except Exception:
            self._restore()
            raise

    def _ensure_parent_dirs(self, directory: Path) -> None:
        missing: list[Path] = []
        cur = directory
        while cur != self.local_repo and not cur.exists():
            missing.append(cur)
            cur = cur.parent
        for d in reversed(missing):
            d.mkdir(parents=True, exist_ok=True)
            self._created_dirs.append(d)

    def _restore(self) -> RestoreVerification:
        files_backup = self.backup_dir / "files"
        restored: list[str] = []
        for rel, (existed_before, mode) in self._pre_existing.items():
            dest = self.local_repo / rel
            if existed_before:
                bkp = files_backup / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bkp, dest)
                if mode is not None:
                    os.chmod(dest, mode)
                restored.append(rel)
            else:
                if dest.exists():
                    dest.unlink()
                    restored.append(rel)

        for created_dir in reversed(self._created_dirs):
            if created_dir.exists() and not any(created_dir.iterdir()):
                created_dir.rmdir()

        post_hashes = snapshot_working_tree_hashes(self.local_repo)
        mismatches: list[str] = []
        all_keys = sorted(set(self._pre_hashes) | set(post_hashes))
        for key in all_keys:
            if self._pre_hashes.get(key) != post_hashes.get(key):
                mismatches.append(key)

        shutil.rmtree(self.backup_dir, ignore_errors=True)
        result = RestoreVerification(
            restored_cleanly=not mismatches,
            restored_paths=tuple(restored),
            mismatches=tuple(mismatches),
        )
        self.restore_result = result
        return result

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        verification = self._restore()
        if not verification.restored_cleanly and exc_type is None:
            raise LocalRepoSyncError(
                "Local repository restore hash mismatch on: "
                + ", ".join(verification.mismatches[:10])
            )
