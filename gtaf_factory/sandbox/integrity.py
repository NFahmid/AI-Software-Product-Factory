"""Post-run workspace integrity checks, performed on the trusted side.

The container can write into the mounted repository, so before anything is
committed the trusted layer inspects what changed. Walks never follow symlinks.
The runner only *reports*; the caller decides whether to abort.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from gtaf_factory.policy_engine.invariants import MIN_FORBIDDEN_FILE_PATTERNS
from gtaf_factory.sandbox.models import IntegrityFinding, IntegrityReport, IntegritySeverity

# The policy minimum; the runner passes the full policy list (minimum + YAML additions).
FORBIDDEN_SECRET_PATTERNS: tuple[str, ...] = MIN_FORBIDDEN_FILE_PATTERNS

# Docker Desktop on Windows stores Linux special files created in a bind mount as
# WSL reparse points, which Python reports as ordinary files. Map them back.
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WSL_REPARSE_TYPES: dict[int, int] = {
    0xA000001D: stat.S_IFLNK,  # IO_REPARSE_TAG_LX_SYMLINK
    0x80000023: stat.S_IFSOCK,  # IO_REPARSE_TAG_AF_UNIX
    0x80000024: stat.S_IFIFO,  # IO_REPARSE_TAG_LX_FIFO
    0x80000025: stat.S_IFCHR,  # IO_REPARSE_TAG_LX_CHR
    0x80000026: stat.S_IFBLK,  # IO_REPARSE_TAG_LX_BLK
}
_NATIVE_REPARSE_TAGS = frozenset({0xA000000C, 0xA0000003})  # NTFS symlink, junction
WSL_SYMLINK_TAG = 0xA000001D
HIGH = IntegritySeverity.HIGH
MEDIUM = IntegritySeverity.MEDIUM


@dataclass(frozen=True)
class WorkspaceSnapshot:
    git_is_dir: bool
    git_config_hash: str | None
    hooks: dict[str, str] = field(default_factory=dict)
    files: frozenset[str] = frozenset()


def effective_mode(st: os.stat_result) -> int:
    """``st_mode``, corrected for Windows reparse points (fails closed on unknown ones)."""
    tag = getattr(st, "st_reparse_tag", 0)
    if tag in _WSL_REPARSE_TYPES:
        return _WSL_REPARSE_TYPES[tag] | 0o777
    attrs = getattr(st, "st_file_attributes", 0)
    if (
        attrs & _FILE_ATTRIBUTE_REPARSE_POINT
        and tag not in _NATIVE_REPARSE_TAGS
        and not stat.S_ISDIR(st.st_mode)
    ):
        return stat.S_IFSOCK | 0o777  # unknown reparse point: report as a special file
    return st.st_mode


def _with_mode(st: os.stat_result, mode: int) -> os.stat_result:
    return os.stat_result((mode, *st[1:10]))


def _hash(path: Path) -> str | None:
    try:
        st = path.lstat()
        if getattr(st, "st_reparse_tag", 0) == WSL_SYMLINK_TAG:
            return "wsl-symlink"
        if not stat.S_ISREG(effective_mode(st)) and not stat.S_ISLNK(st.st_mode):
            return f"special:{stat.S_IFMT(effective_mode(st))}"
        if stat.S_ISLNK(st.st_mode):
            return "symlink:" + os.readlink(path)
        if not stat.S_ISREG(st.st_mode):
            return f"special:{stat.S_IFMT(st.st_mode)}"
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _walk(root: Path) -> Iterator[tuple[str, os.stat_result]]:
    """Yield (posix relative path, lstat) for every entry; never follows symlinks."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            rel = Path(entry.path).relative_to(root).as_posix()
            mode = effective_mode(st)
            if mode != st.st_mode:
                st = _with_mode(st, mode)
            if stat.S_ISDIR(st.st_mode) and _is_junction(entry.path):
                # Report a Windows junction like a symlink and never descend into it.
                st = os.stat_result((stat.S_IFLNK | 0o777, *st[1:10]))
            yield rel, st
            if stat.S_ISDIR(st.st_mode):
                stack.append(Path(entry.path))


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction and isjunction(path))


def _is_git_internal(rel: str) -> bool:
    return rel == ".git" or rel.startswith(".git/")


def _hooks(git_dir: Path) -> dict[str, str]:
    hooks_dir = git_dir / "hooks"
    if hooks_dir.is_symlink() or not hooks_dir.is_dir():
        return {}
    result: dict[str, str] = {}
    for entry in os.scandir(hooks_dir):
        digest = _hash(Path(entry.path))
        if digest is not None:
            result[entry.name] = digest
    return result


def snapshot_workspace(path: Path) -> WorkspaceSnapshot:
    git_dir = path / ".git"
    git_is_dir = git_dir.is_dir() and not git_dir.is_symlink()
    files = frozenset(
        rel for rel, st in _walk(path) if not _is_git_internal(rel) and not stat.S_ISDIR(st.st_mode)
    )
    return WorkspaceSnapshot(
        git_is_dir=git_is_dir,
        git_config_hash=_hash(git_dir / "config") if git_is_dir else None,
        hooks=_hooks(git_dir) if git_is_dir else {},
        files=files,
    )


def _symlink_escapes(link: Path, root: Path) -> bool:
    try:
        target = os.readlink(link)
    except (OSError, ValueError):
        # Unreadable target (e.g. a WSL symlink on a Windows host): cannot be
        # verified, so treat it as escaping.
        return True
    if os.path.isabs(target):
        candidate = os.path.normpath(target)
    else:
        candidate = os.path.normpath(os.path.join(os.path.dirname(link), target))
    root_str = os.path.normpath(str(root))
    try:
        return os.path.commonpath([candidate, root_str]) != root_str
    except ValueError:  # different drives on Windows
        return True


def check_workspace(
    path: Path,
    snapshot: WorkspaceSnapshot,
    *,
    max_total_bytes: int,
    forbidden_patterns: tuple[str, ...] = FORBIDDEN_SECRET_PATTERNS,
) -> IntegrityReport:
    """Inspect the workspace after a run against its snapshot from before it.

    There is deliberately no per-file size limit: a repository's own assets (a database, a model)
    and a stack's build output and package caches are large, and a file's size says nothing about
    whether the run tampered with the workspace. What is checked is tampering (``.git``, hooks,
    links out of the folder, special files), new files that look like secrets, and the total size.
    """
    findings: list[IntegrityFinding] = []
    root = path.resolve()

    def add(severity: IntegritySeverity, rel: str, reason: str) -> None:
        findings.append(IntegrityFinding(severity=severity, path=rel, reason=reason))

    git_dir = root / ".git"
    if snapshot.git_is_dir:
        if git_dir.is_symlink() or not git_dir.is_dir():
            add(HIGH, ".git", ".git was replaced by a file or symlink")
        else:
            if _hash(git_dir / "config") != snapshot.git_config_hash:
                add(HIGH, ".git/config", ".git/config was modified")
            for name, digest in _hooks(git_dir).items():
                if name.endswith(".sample"):
                    continue
                if name not in snapshot.hooks:
                    add(HIGH, f".git/hooks/{name}", "new git hook")
                elif snapshot.hooks[name] != digest:
                    add(HIGH, f".git/hooks/{name}", "modified git hook")
            head = git_dir / "HEAD"
            try:
                head_text = head.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                head_text = ""
            if head.is_symlink():
                add(HIGH, ".git/HEAD", "HEAD is a symlink")
            elif head_text.startswith("ref:"):
                ref = head_text[4:].strip()
                if not ref.startswith("refs/heads/") or ".." in ref:
                    add(HIGH, ".git/HEAD", f"HEAD points outside refs/heads/ ({ref[:100]})")
    elif git_dir.is_dir() and not git_dir.is_symlink():
        pass  # no .git before the run; a new one is treated like any other files

    files_scanned = 0
    total = 0
    for rel, st in _walk(root):
        mode = st.st_mode
        full = root / rel
        if stat.S_ISLNK(mode):
            if _symlink_escapes(full, root):
                add(HIGH, rel, "symlink points outside the workspace")
            continue
        if stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
            add(HIGH, rel, "special file (device, FIFO or socket)")
            continue
        if not stat.S_ISREG(mode):
            continue
        files_scanned += 1
        total += st.st_size
        if _is_git_internal(rel):
            continue
        name = rel.rsplit("/", 1)[-1].casefold()
        if rel not in snapshot.files and any(
            fnmatchcase(name, p.casefold()) for p in forbidden_patterns
        ):
            add(MEDIUM, rel, "new file matches a forbidden secret pattern")
    if total > max_total_bytes:
        add(MEDIUM, ".", f"workspace is {total} bytes (limit {max_total_bytes})")
    return IntegrityReport(findings=findings, files_scanned=files_scanned, total_bytes=total)


def workspace_size_exceeds(path: Path, limit: int) -> tuple[bool, int]:
    """Early-exit size walk for the watchdog: stops as soon as ``limit`` is passed."""
    total = 0
    for _rel, st in _walk(path):
        if stat.S_ISREG(st.st_mode):
            total += st.st_size
            if total > limit:
                return True, total
    return False, total
