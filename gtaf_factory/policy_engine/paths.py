"""Pure matching of changed repository paths against the forbidden-change policy.

Two kinds of pattern, both case-insensitive:

* a pattern **without** ``/`` (``.gitlab-ci.yml``, ``.env.*``, ``*.pem``, ``.git``)
  matches any path *component* at any depth, so it also covers nested copies and
  everything below a directory with that name;
* a pattern **with** ``/`` (``.github/**``, ``ci/*.yml``) is anchored at the repository
  root: ``*`` stays inside one component, ``**`` crosses components, ``?`` is one
  non-separator character.

A path that is absolute, contains ``..`` or a NUL byte is always refused: it points
outside the repository.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from fnmatch import fnmatchcase
from functools import lru_cache


def _segments(path: str) -> list[str]:
    return [part for part in path.replace("\\", "/").split("/") if part not in {"", "."}]


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _escapes_repository(path: str) -> bool:
    normalised = path.replace("\\", "/")
    return (
        "\x00" in path
        or normalised.startswith("/")
        or bool(re.match(r"[A-Za-z]:", normalised))
        or ".." in _segments(normalised)
    )


def _matches(path: str, segments: list[str], pattern: str) -> bool:
    folded = pattern.casefold()
    if "/" not in folded:
        return any(fnmatchcase(part.casefold(), folded) for part in segments)
    return _glob_regex(folded).match("/".join(segments).casefold()) is not None


def path_matches(path: str, pattern: str) -> bool:
    """``path`` (repository-relative) matches ``pattern`` with the syntax described above."""
    if _escapes_repository(path):
        return False
    segments = _segments(path)
    return bool(segments) and _matches(path, segments, pattern)


def find_forbidden_changes(
    paths: Collection[str],
    *,
    file_patterns: Collection[str],
    path_patterns: Collection[str],
) -> list[str]:
    """``"<path>: <reason>"`` for every changed path the policy forbids (empty = all fine).

    ``file_patterns`` are the credential-like file names (matched against the last
    component only); ``path_patterns`` are the forbidden-change patterns described above.
    """
    problems: list[str] = []
    for path in paths:
        if _escapes_repository(path):
            problems.append(f"{path}: points outside the repository")
            continue
        segments = _segments(path)
        if not segments:
            continue
        if any(fnmatchcase(segments[-1].casefold(), p.casefold()) for p in file_patterns):
            problems.append(f"{path}: matches a credential-like file pattern")
            continue
        hit = next((p for p in path_patterns if _matches(path, segments, p)), None)
        if hit is not None:
            problems.append(f"{path}: matches the forbidden change path {hit!r}")
    return problems
