"""Read-only, size-limited view of a checked-out repository, for orientation only.

Reads at most: a few allowlisted instruction files (README, CONTRIBUTING, AGENTS.md,
...), marker files by *name* (to guess the stack) and a file listing. It never reads
``.env*``, key or credential files, never leaves the workspace (symlinks that point
outside are skipped) and runs the shared redaction over every loaded text.

Everything returned is untrusted data about the project. It is passed to the agent
fenced and labelled as reference material (see ``render.py``); that reduces, but does
not remove, the chance of repository text steering the agent.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from gtaf_factory.agents.engineer.context.budget import ContextBudget
from gtaf_factory.agents.engineer.context.models import InstructionFile, RepositoryContext
from gtaf_factory.agents.engineer.context.strategy import DEFAULT_STRATEGY, ContextStrategy
from gtaf_factory.agents.engineer.models import RepositoryMetadata
from gtaf_factory.factory_common.redaction import redact_secrets

GIT_TIMEOUT_SECONDS = 15
_MAX_WALK_FILES = 20_000
_TRUNCATION_MARKER_ROOM = 48
# Never read, and never listed in the file tree.
_DENIED_NAME = re.compile(
    r"(?i)^(\.env(\..*)?|\.envrc|\.netrc|\.npmrc|\.pypirc|\.git-credentials|"
    r"id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|"
    r".*\.(pem|key|p12|pfx|jks|keystore|kdbx|tfvars)|"
    r".*(credential|secret|private[-_]?key).*|terraform\.tfstate.*)$"
)
_DENIED_DIRS = frozenset({".git", ".ssh", ".aws", ".gnupg", ".kube"})
_WALK_SKIPPED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
        ".idea",
        ".vscode",
    }
)
#: How many folder levels below the root are searched for marker files when the root has none.
#: Level 0 is the root itself; ``backend/`` is level 1, ``apps/api/`` is level 2, and so on.
MAX_MARKER_DEPTH = 6
# marker file -> language (best effort; see ``_find_markers`` for where they are looked for)
_MARKERS: tuple[tuple[str, str], ...] = (
    ("pyproject.toml", "Python"),
    ("setup.py", "Python"),
    ("requirements.txt", "Python"),
    ("Pipfile", "Python"),
    ("package.json", "JavaScript"),
    ("tsconfig.json", "TypeScript"),
    ("go.mod", "Go"),
    ("Cargo.toml", "Rust"),
    ("pom.xml", "Java"),
    ("build.gradle", "Java"),
    ("build.gradle.kts", "Kotlin"),
    ("Gemfile", "Ruby"),
    ("composer.json", "PHP"),
    ("mix.exs", "Elixir"),
    ("pubspec.yaml", "Dart"),
)
_GIT_ENV_NAMES = ("PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR", "LANG")


def load_repository_context(
    workspace: Path,
    *,
    budget: ContextBudget | None = None,
    strategy: ContextStrategy = DEFAULT_STRATEGY,
    repo_name: str | None = None,
    base_branch: str | None = None,
    feature_branch: str | None = None,
) -> RepositoryContext:
    """Collect metadata, allowlisted instruction files and a short file tree."""
    budget = budget or ContextBudget()
    root = workspace.resolve()
    if not root.is_dir():
        raise NotADirectoryError(f"workspace is not a directory: {workspace}")

    # The files are listed once and shared by the marker search and the file tree (git runs once).
    marker_files, languages, listing = _find_markers(root)

    instruction_files: list[InstructionFile] = []
    skipped: list[str] = []
    if strategy.include_repo_instructions:
        instruction_files, skipped = _load_instruction_files(root, budget, strategy)

    tree: list[str] = []
    omitted = 0
    source = "none"
    if strategy.include_file_tree and budget.file_tree_max_entries > 0:
        tree, omitted, source = _file_tree(root, budget, listing)

    return RepositoryContext(
        metadata=RepositoryMetadata(
            name=repo_name or root.name,
            base_branch=base_branch,
            feature_branch=feature_branch,
            languages=languages,
        ),
        marker_files=marker_files,
        instruction_files=instruction_files,
        skipped_files=skipped,
        file_tree=tree,
        tree_omitted_entries=omitted,
        tree_source=source,  # type: ignore[arg-type]
    )


def is_denied_name(name: str) -> bool:
    """True for file names that are never read or listed (``.env*``, keys, credentials)."""
    return bool(_DENIED_NAME.match(name))


def _top_level_names(root: Path) -> set[str]:
    try:
        return {entry.name.casefold() for entry in os.scandir(root)}
    except OSError:
        return set()


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root)
    except (ValueError, OSError):
        return False
    return True


def _find_case_insensitive(root: Path, relative: str) -> Path | None:
    """Locate ``relative`` under ``root`` matching each path part case-insensitively."""
    current = root
    for part in relative.split("/"):
        try:
            match = next(
                (e.name for e in os.scandir(current) if e.name.casefold() == part.casefold()),
                None,
            )
        except OSError:
            return None
        if match is None:
            return None
        current = current / match
    return current


def _load_instruction_files(
    root: Path, budget: ContextBudget, strategy: ContextStrategy
) -> tuple[list[InstructionFile], list[str]]:
    loaded: list[InstructionFile] = []
    skipped: list[str] = []
    remaining = budget.repo_instructions_max_chars
    for relative in strategy.instruction_files:
        found = _find_case_insensitive(root, relative)
        if found is None:
            continue
        label = found.relative_to(root).as_posix()
        if is_denied_name(found.name) or any(p in _DENIED_DIRS for p in found.parts):
            skipped.append(f"{label}: denied file name")
            continue
        if not _inside(found, root):
            skipped.append(f"{label}: symlink points outside the workspace")
            continue
        real = found.resolve()
        if not real.is_file():
            skipped.append(f"{label}: not a regular file")
            continue
        if remaining <= _TRUNCATION_MARKER_ROOM:
            skipped.append(f"{label}: not loaded (total instruction-file budget used)")
            continue
        limit = min(budget.repo_instruction_file_max_chars, remaining)
        item = _read_limited(real, label, limit)
        if item is None:
            skipped.append(f"{label}: binary or unreadable")
            continue
        loaded.append(item)
        remaining -= len(item.text)
    return loaded, skipped


def _read_limited(path: Path, label: str, max_chars: int) -> InstructionFile | None:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            raw = handle.read(max_chars * 4 + 4)  # <= 4 bytes per character
    except OSError:
        return None
    if b"\x00" in raw[:4096]:
        return None
    unread = max(0, size - len(raw))
    text = redact_secrets(raw.decode("utf-8", errors="replace"))
    omitted = unread
    if len(text) > max_chars:
        kept = text[: max(0, max_chars - _TRUNCATION_MARKER_ROOM)]
        omitted += len(text.encode("utf-8")) - len(kept.encode("utf-8"))
        text = kept
    if omitted:
        text = f"{text.rstrip()}\n[truncated: {omitted} bytes omitted]"
    return InstructionFile(path=label, text=text, size_bytes=size, omitted_bytes=omitted)


def _list_files(root: Path) -> tuple[list[str], str]:
    """The repository's files (relative, ``/``-separated) and where the list came from."""
    files = _git_files(root)
    if files is not None:
        return files, "git"
    return _walk_files(root), "walk"


_LANGUAGE_OF = dict(_MARKERS)
_MARKER_ORDER = {name.casefold(): index for index, (name, _) in enumerate(_MARKERS)}
_CANONICAL = {name.casefold(): name for name, _ in _MARKERS}


def _languages_of(markers: list[str]) -> list[str]:
    """The languages the marker files of ONE folder stand for."""
    languages = list(dict.fromkeys(_LANGUAGE_OF[name] for name in markers))
    if "tsconfig.json" in markers and "JavaScript" in languages:
        languages.remove("JavaScript")  # a TypeScript project is not also reported as plain JS
    return languages


def _find_markers(
    root: Path,
) -> tuple[list[str], list[str], tuple[list[str], str] | None]:
    """The marker files that say what the repository is written in, and the languages they mean.

    The root is looked at first. If it has no marker file, the folders one level below it are
    looked at (all of them), then two levels below, and so on up to ``MAX_MARKER_DEPTH``; the
    search stops at the first level that has any, so a repository whose root already says what it
    is never has its subfolders (examples, fixtures) counted. Marker files in the root are named
    plainly (``pyproject.toml``); deeper ones by their path (``backend/requirements.txt``).

    Folders that are never searched: dependency and build folders, hidden folders, and anything
    ``.gitignore`` excludes (the listing is git's own when the folder is a git checkout).

    Returns ``(marker_files, languages, listing)``; the listing is returned so the file tree can
    reuse it (it is only made when the root has no marker).
    """
    top_level = _top_level_names(root)
    at_root = [name for name, _ in _MARKERS if name.casefold() in top_level]
    if at_root:
        return at_root, _languages_of(at_root), None

    listing = _list_files(root)
    files, _source = listing
    # depth -> folder -> the marker files in it (their names as they are on disk)
    found: dict[int, dict[str, list[str]]] = {}
    for path in files:
        parts = path.split("/")
        folders, name = parts[:-1], parts[-1]
        if not folders or name.casefold() not in _MARKER_ORDER or len(folders) > MAX_MARKER_DEPTH:
            continue
        if any(p in _WALK_SKIPPED_DIRS or p in _DENIED_DIRS or p.startswith(".") for p in folders):
            continue
        found.setdefault(len(folders), {}).setdefault("/".join(folders), []).append(name)
    if not found:
        return [], [], listing

    folders_at_level = found[min(found)]
    marker_files: list[str] = []
    languages: list[str] = []
    for folder in sorted(folders_at_level):
        names = sorted(folders_at_level[folder], key=lambda n: _MARKER_ORDER[n.casefold()])
        marker_files.extend(f"{folder}/{name}" for name in names)
        canonical = [_CANONICAL[name.casefold()] for name in names]
        languages.extend(lang for lang in _languages_of(canonical) if lang not in languages)
    return marker_files, languages, listing


def _file_tree(
    root: Path, budget: ContextBudget, listing: tuple[list[str], str] | None = None
) -> tuple[list[str], int, str]:
    files, source = listing if listing is not None else _list_files(root)
    entries: set[str] = set()
    for path in files:
        parts = path.split("/")
        if is_denied_name(parts[-1]) or any(p in _DENIED_DIRS for p in parts[:-1]):
            continue
        if len(parts) > budget.file_tree_max_depth:
            entries.add("/".join(parts[: budget.file_tree_max_depth]) + "/")
        else:
            entries.add(path)
    ordered = sorted(entries)
    kept: list[str] = []
    used = 0
    for entry in ordered:
        if len(kept) >= budget.file_tree_max_entries or used + len(entry) + 1 > (
            budget.file_tree_max_chars
        ):
            break
        kept.append(entry)
        used += len(entry) + 1
    return kept, len(ordered) - len(kept), source


def _git_files(root: Path) -> list[str] | None:
    """Tracked plus untracked-but-not-ignored files (so ``.gitignore`` is respected)."""
    env = {name: os.environ[name] for name in _GIT_ENV_NAMES if name in os.environ}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    try:
        completed = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    names = completed.stdout.decode("utf-8", errors="replace").split("\0")
    return sorted({n for n in names if n})


def _walk_files(root: Path) -> list[str]:
    found: list[str] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        # Links (symlinks, Windows junctions) that leave the workspace are not entered.
        dirs[:] = sorted(
            d for d in dirs if d not in _WALK_SKIPPED_DIRS and _inside(Path(current) / d, root)
        )
        for name in sorted(names):
            found.append((Path(current) / name).relative_to(root).as_posix())
            if len(found) >= _MAX_WALK_FILES:
                return found
    return found
