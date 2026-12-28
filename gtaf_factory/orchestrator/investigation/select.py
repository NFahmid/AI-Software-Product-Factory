"""Choosing and cutting the files an investigation reads (no model, no network).

The story's own words are the search: every word of four letters or more that the story, its
criteria and the user's request use is looked for in the repository's source files. The files with
the most distinct words (path names count extra) are read, with the neighbours that usually hold the
rest of the picture (the urls, permissions and models next to a views file; the file that defines
the project's shared request helper). A file longer than its share is cut to windows around the
lines that matched, so a 900-line views file shows the class the story is about and not its start;
when the other files leave room in the total, a cut file is shown whole after all. What was not
shown is written in the excerpt and returned as ``Coverage``: a model that is not told where a file
was cut reads the gap as code that does not exist.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gtaf_factory.agents.repo_profile.code_map import _read
from gtaf_factory.agents.repo_profile.helpers import find_wrappers, read_sources

MAX_FILES = 12
MAX_NEIGHBOURS = 6
TOTAL_CHARS = 70_000
PER_FILE_CHARS = 7_000
MAX_SCAN_BYTES = 200_000
WINDOW_LINES = 24
MAX_LINE_CHARS = 180
#: How many unseen line ranges are spelled out before "+N more".
MAX_RANGES_NAMED = 12

_SKIP = re.compile(
    r"(?:^|/)(?:migrations|tests?|__tests__|__mocks__|node_modules|dist|build|vendor|venv|\.venv|"
    r"static|locale|fixtures)/|(?:^|/)test_[^/]*$|\.(?:test|spec)\.[a-z]+$|"
    r"(?:package-lock\.json|yarn\.lock|pnpm-lock\.yaml|\.min\.js|\.svg|\.png|\.jpg|\.lock)$",
    re.I,
)
_SOURCE = (
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".java",
    ".kt",
    ".go",
    ".rb",
    ".php",
    ".dart",
    ".cs",
)
#: Files next to a chosen file that usually complete the picture of it.
_NEIGHBOURS = ("urls.py", "permissions.py", "models.py", "serializers.py", "router.py")
_STOP = frozenset(
    "about after again also always been being both could does each every from have into just "
    "make many more most must only other over same should some such than that their them then "
    "there these they this those through under until upon user users want when where which while "
    "will with without would your page pages story able allow allowed need needs make makes".split()
)


def terms_of(*texts: str) -> list[str]:
    """The distinct search words of ``texts``, most frequent first (light plural stripping)."""
    counts: Counter[str] = Counter()
    for text in texts:
        for word in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", text or ""):
            lowered = word.lower()
            if lowered in _STOP:
                continue
            counts[lowered[:-1] if lowered.endswith("s") and len(lowered) > 4 else lowered] += 1
    return [word for word, _ in counts.most_common(40)]


@dataclass(frozen=True, slots=True)
class Chosen:
    path: str
    score: int
    why: str


def is_candidate(path: str) -> bool:
    return path.endswith(_SOURCE) and not _SKIP.search(path)


def choose_files(
    root: Path, names: Sequence[str], terms: Sequence[str], *, limit: int = MAX_FILES
) -> list[Chosen]:
    """The most related source files, then their neighbours and the shared helper's file."""
    if not terms:
        return []
    scored: list[tuple[int, str]] = []
    for name in names:
        if not is_candidate(name):
            continue
        text = (_read(root, name) or "")[:MAX_SCAN_BYTES].lower()
        if not text:
            continue
        path = name.lower()
        score = 0
        for term in terms:
            hits = text.count(term)
            if hits:
                score += 1 + min(hits, 5)
            if term in path:
                score += 4
        if score:
            scored.append((score, name))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = [Chosen(name, score, "mentions the story's words") for score, name in scored[:limit]]
    if not chosen:
        return []  # nothing in the repository is about this story: no neighbours to add either
    known = {c.path for c in chosen}
    extra: list[Chosen] = []
    present = set(names)
    for item in list(chosen):
        folder = item.path.rsplit("/", 1)[0] if "/" in item.path else ""
        for neighbour in _NEIGHBOURS:
            candidate = f"{folder}/{neighbour}" if folder else neighbour
            if candidate in present and candidate not in known and is_candidate(candidate):
                known.add(candidate)
                extra.append(Chosen(candidate, 0, f"next to {item.path}"))
    helpers = find_wrappers(read_sources(root, [n for n in names if is_candidate(n)]))
    for helper in helpers[:1]:
        if helper.path not in known:
            known.add(helper.path)
            extra.append(Chosen(helper.path, 0, f"defines the shared request helper {helper.name}"))
    return [*chosen, *extra[:MAX_NEIGHBOURS]]


@dataclass(frozen=True, slots=True)
class Coverage:
    """Which lines of one file the model was not given, or was given only the start of."""

    total_lines: int
    unread: tuple[int, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.unread


@dataclass(frozen=True, slots=True)
class Excerpts:
    text: str
    files: list[str]
    #: One entry for every path in ``files``.
    coverage: dict[str, Coverage]


def line_ranges(numbers: Sequence[int]) -> str:
    """``56-95, 145`` for sorted line numbers."""
    spans: list[list[int]] = []
    for number in numbers:
        if spans and number == spans[-1][1] + 1:
            spans[-1][1] = number
        else:
            spans.append([number, number])
    named = [f"{a}-{b}" if a != b else str(a) for a, b in spans[:MAX_RANGES_NAMED]]
    more = len(spans) - MAX_RANGES_NAMED
    return ", ".join(named) + (f" (+{more} more)" if more > 0 else "")


def _row(number: int, line: str) -> str:
    return f"L{number}: {line}"


def _clipped_row(number: int, line: str) -> str:
    if len(line) <= MAX_LINE_CHARS:
        return _row(number, line)
    return _row(number, line[:MAX_LINE_CHARS]) + " ...(rest of line not shown)"


def _whole(lines: Sequence[str]) -> str:
    return "\n".join(_row(i, line) for i, line in enumerate(lines, 1))


def _gap(first: int, last: int) -> str:
    return (
        f"... (lines {first}-{last} not shown)"
        if first != last
        else f"... (line {first} not shown)"
    )


def _show(lines: Sequence[str], terms: Iterable[str], budget: int) -> tuple[str, tuple[int, ...]]:
    """``(excerpt, line numbers not fully shown)`` of one file within ``budget`` characters."""
    whole = _whole(lines)
    if len(whole) <= budget:
        return whole, ()
    clipped = {i for i, line in enumerate(lines, 1) if len(line) > MAX_LINE_CHARS}
    short = "\n".join(_clipped_row(i, line) for i, line in enumerate(lines, 1))
    if len(short) <= budget:
        return short, tuple(sorted(clipped))
    needles = [t for t in terms if t]
    hits = [
        (sum(line.lower().count(t) for t in needles), index) for index, line in enumerate(lines)
    ]
    best = sorted((h for h in hits if h[0]), key=lambda h: (-h[0], h[1]))[:6]
    keep: set[int] = set(range(min(12, len(lines))))  # the top of the file: imports, class heads
    for _, index in best:
        keep.update(range(max(0, index - WINDOW_LINES), min(len(lines), index + WINDOW_LINES + 1)))
    out: list[str] = []
    shown: set[int] = set()
    previous = -1
    size = 0
    for index in sorted(keep):
        row = _clipped_row(index + 1, lines[index])
        if size + len(row) > budget:
            break
        if index != previous + 1:
            out.append(_gap(previous + 2, index))
        out.append(row)
        shown.add(index + 1)
        size += len(row) + 1
        previous = index
    if previous + 1 < len(lines):
        out.append(_gap(previous + 2, len(lines)))
    unread = (set(range(1, len(lines) + 1)) - shown) | clipped
    return "\n".join(out), tuple(sorted(unread))


def excerpt(text: str, terms: Iterable[str], budget: int = PER_FILE_CHARS) -> str:
    """``text`` with line numbers; cut to windows around the matching lines when too long."""
    return _show(text.splitlines(), terms, budget)[0]


def _block(item: Chosen, body: str, coverage: Coverage) -> str:
    seen = (
        f"[COMPLETE: all {coverage.total_lines} lines are shown]"
        if coverage.complete
        else f"[PARTIAL: of {coverage.total_lines} lines these are NOT shown (or only their "
        f"start): {line_ranges(coverage.unread)}]"
    )
    return f"=== {item.path} ({item.why}) ===\n{seen}\n{body}"


def build_excerpts(
    root: Path, chosen: Sequence[Chosen], terms: Sequence[str], *, total: int = TOTAL_CHARS
) -> Excerpts:
    """Each file under a ``=== path (why) ===`` heading that says how much of it is shown.

    Every file first gets its share; what is then left of ``total`` goes to showing cut files
    whole, the most related first.
    """
    parts: list[str] = []
    picked: list[tuple[Chosen, list[str]]] = []
    coverage: dict[str, Coverage] = {}
    used = 0
    for item in chosen:
        text = _read(root, item.path)
        if not text:
            continue
        lines = text.splitlines()
        body, unread = _show(lines, terms, min(PER_FILE_CHARS, max(1500, total - used)))
        seen = Coverage(len(lines), unread)
        block = _block(item, body, seen)
        if used + len(block) > total:
            break
        parts.append(block)
        picked.append((item, lines))
        coverage[item.path] = seen
        used += len(block) + 2
    for index, (item, lines) in enumerate(picked):
        if coverage[item.path].complete:
            continue
        seen = Coverage(len(lines))
        block = _block(item, _whole(lines), seen)
        extra = len(block) - len(parts[index])
        if used + extra <= total:
            parts[index] = block
            coverage[item.path] = seen
            used += extra
    return Excerpts("\n\n".join(parts), [item.path for item, _ in picked], coverage)


def path_of(where: str) -> str:
    """``path`` from ``path:line`` (or ``path:line-line``); '' for text that is not a place."""
    head = where.strip().split(" ")[0]
    head = re.sub(r":\d+(?:-\d+)?$", "", head)
    return head if "/" in head or "." in head else ""


def existing_paths(root: Path, wheres: Mapping[str, Any] | Iterable[str]) -> set[str]:
    return {w for w in wheres if (p := path_of(w)) and (root / p).is_file()}
