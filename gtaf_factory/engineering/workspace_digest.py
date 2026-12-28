"""Host-side view of what changed in a workspace, computed without running git.

The trusted side hashes the working tree before the sandbox runs and again
afterwards. The result is an independent answer to "which paths changed?" that the
commit's own file list is later checked against.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from pathlib import Path

from gtaf_factory.stacks import get_registry

# Written to ``.git/info/exclude`` by the host before any sandbox step. They are
# local to the clone and never committed. The digest ignores the same names so
# that a failure of the exclusion shows up as a mismatch with the commit.
# The agent runs the repository's own checks (pytest, mypy, ruff ...) inside the clone, and those
# write their caches next to the code. They are not part of the change.
JUNK_EXCLUDES: tuple[str, ...] = (
    "__pycache__/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".hypothesis/",
    "*.pyc",
)
_BASE_JUNK_DIRS = frozenset(
    {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".hypothesis"}
)


def _junk_dirs() -> frozenset[str]:
    """Directories nothing real ever lives in: the interpreter caches, and what the stack
    registry's toolchains add (Dart and Flutter: the packages the install step fetched, the tools'
    working files). Read from the registry each time, so a stack added during a session counts."""
    return _BASE_JUNK_DIRS | get_registry().junk_dirs()


def _junk_files() -> frozenset[str]:
    """File names the stack's tools write wherever the project is (``android/local.properties``)."""
    return get_registry().junk_files()


def stack_excludes(repo: Path) -> tuple[str, ...]:
    """The extra ``.git/info/exclude`` patterns this repository's stack needs: the registry's junk
    directories everywhere, plus the root files its tools write in a repository of that stack
    (found by the stack's marker file, for example ``pubspec.yaml``: ``build/`` is real source
    elsewhere)."""
    registry = get_registry()
    return (
        tuple(sorted(f"{name}/" for name in registry.junk_dirs()))
        + tuple(sorted(registry.junk_files()))
        + registry.root_junk_patterns(repo)
    )


def is_junk(
    rel: str,
    root_junk: tuple[str, ...] = (),
    junk_dirs: frozenset[str] | None = None,
    junk_files: frozenset[str] | None = None,
) -> bool:
    parts = rel.split("/")
    dirs = junk_dirs if junk_dirs is not None else _junk_dirs()
    files = junk_files if junk_files is not None else _junk_files()
    return (
        any(part in dirs for part in parts)
        or parts[-1] in files
        or parts[-1].endswith(".pyc")
        or parts[0] in root_junk
    )


def write_local_excludes(repo: Path, patterns: tuple[str, ...] = JUNK_EXCLUDES) -> list[str]:
    """Append ``patterns`` to ``.git/info/exclude`` (idempotent); returns what was added."""
    exclude = repo / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [p for p in patterns if p not in present]
    if missing:
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        with exclude.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(prefix + "# ai-factory: never commit interpreter/test caches\n")
            handle.write("\n".join(missing) + "\n")
    return missing


def _entry_digest(path: Path, st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode):
        try:
            return "symlink:" + os.readlink(path)
        except OSError:
            return "symlink:?"
    if not stat.S_ISREG(st.st_mode):
        return f"special:{stat.S_IFMT(st.st_mode)}"
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return "unreadable"
    return digest.hexdigest()


GIT_TIMEOUT_SECONDS = 30


def ignored_by_git(repo: Path) -> tuple[frozenset[str], frozenset[str]]:
    """``(files, directories)`` that are untracked and ignored by the repository's own ignore rules
    (``.gitignore`` files and ``.git/info/exclude``), as relative posix paths; directories are
    collapsed (``frontend/.cache``) and listed without a trailing slash.

    Such a path can never be part of a commit, so it is not part of the change: a build tool that
    writes ``tsconfig.tsbuildinfo`` or ``.eslintcache`` next to the code, in a project that ignores
    them, leaves nothing to commit. Tracked files are never listed, even when a rule matches them.
    Empty when git cannot answer (then everything counts, as before)."""
    try:
        done = subprocess.run(
            [
                "git",
                "ls-files",
                "--others",
                "--ignored",
                "--exclude-standard",
                "--directory",
                "-z",
            ],
            cwd=repo,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset(), frozenset()
    if done.returncode != 0:
        return frozenset(), frozenset()
    files: set[str] = set()
    directories: set[str] = set()
    for raw in done.stdout.decode("utf-8", "replace").split("\0"):
        if not raw:
            continue
        if raw.endswith("/"):
            directories.add(raw.rstrip("/"))
        else:
            files.add(raw)
    return frozenset(files), frozenset(directories)


def digest_workspace(repo: Path) -> dict[str, str]:
    """Relative posix path -> content digest for every non-directory entry outside the
    top-level ``.git``, the junk the host excludes, and what git ignores. Never follows symlinks."""
    result: dict[str, str] = {}
    root_junk = get_registry().root_junk_names(repo)
    junk_dirs = _junk_dirs()
    junk_files = _junk_files()
    ignored_files, ignored_dirs = ignored_by_git(repo)
    stack = [repo]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            rel = Path(entry.path).relative_to(repo).as_posix()
            if rel == ".git":
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode) and not entry.is_symlink():
                if not is_junk(rel, root_junk, junk_dirs, junk_files) and rel not in ignored_dirs:
                    stack.append(Path(entry.path))
                continue
            if is_junk(rel, root_junk, junk_dirs, junk_files) or rel in ignored_files:
                continue
            result[rel] = _entry_digest(Path(entry.path), st)
    return result


def changed_paths(before: dict[str, str], after: dict[str, str]) -> frozenset[str]:
    return frozenset(
        path for path in before.keys() | after.keys() if before.get(path) != after.get(path)
    )
