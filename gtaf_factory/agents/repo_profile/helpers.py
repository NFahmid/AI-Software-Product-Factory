"""Shared request helpers and the files that bypass them (JavaScript and TypeScript).

A project that has a function every API call goes through (``authenticatedFetch``: it sends the
token and, on a 401, renews it and retries) and a file that calls ``fetch()`` with its own copy of
that header, cannot renew a session in that file. The factory's run on a school app asked a Design agent
to "renew the session like the other pages do"; nothing told it which pages used the helper and
which did not, so it wrote a second renewal mechanism and left the file that was actually broken.

``find_wrappers`` finds the helpers, ``find_bypasses`` the files that skip them. Both read text only
(no model, no network). The profile states the result as an invariant (``inv:helper:<name>``) and
the ``helper-bypass`` CI check (``validation_engine/checks/helper_bypass.py``) reports a change that
adds another bypass, or a story about the session that leaves one in place.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

JS_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs")
_SKIP_PARTS = frozenset({"node_modules", "dist", "build", ".next", "coverage", "vendor"})
_TEST_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|__mocks__|spec|specs|e2e|cypress)/|\.(?:test|spec)\.[a-z]+$",
    re.I,
)
MAX_BODY_CHARS = 6000

_DEF_RES = (
    re.compile(
        r"(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+(?P<name>\w*[Ff]etch\w*)\s*\("
    ),
    re.compile(
        r"(?:export\s+)?(?:const|let)\s+(?P<name>\w*[Ff]etch\w*)\s*(?::[^=]+)?=\s*(?:async\s*)?"
        r"(?:\([^)]*\)|\w+)\s*(?::[^=>]+)?=>"
    ),
)
_BARE_FETCH_RE = re.compile(r"(?<![\w.$])fetch\s*\(")
_AUTH_HINT_RE = re.compile(r"Authorization|getAccessToken|accessToken|Bearer", re.I)
#: What a single ``fetch()`` call carries when it handles the token itself.
_CALL_AUTH_RE = re.compile(
    r"Authorization|getAccessToken|getAuthHeaders|authHeaders|accessToken|Bearer", re.I
)
_CALL_WINDOW = 400
_RENEWS_RE = re.compile(r"\b401\b|refresh", re.I)


@dataclass(frozen=True, slots=True)
class Wrapper:
    """A function that wraps ``fetch``: where it is, and whether it renews the session."""

    name: str
    path: str
    line: int
    renews: bool
    uses: int = 0


@dataclass(frozen=True, slots=True)
class Bypass:
    """A file that calls ``fetch()`` with its own authorisation instead of using a wrapper."""

    path: str
    calls: int
    line: int
    #: The file also calls a wrapper; these calls are the ones that still go around it.
    partial: bool = False


def is_source(path: str) -> bool:
    """A non-test JavaScript or TypeScript file outside dependency and build folders."""
    if not path.endswith(JS_SUFFIXES) or path.endswith(".d.ts"):
        return False
    parts = path.split("/")
    return not (_SKIP_PARTS & set(parts)) and not _TEST_RE.search(path)


def _body(text: str, start: int) -> str:
    """The text from ``start`` to the end of the first balanced ``{ ... }`` after it."""
    open_at = text.find("{", start)
    if open_at == -1:
        return text[start : start + 400]
    depth = 0
    limit = min(len(text), open_at + MAX_BODY_CHARS)
    for index in range(open_at, limit):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_at : index + 1]
    return text[open_at:limit]


def find_wrappers(texts: Mapping[str, str]) -> list[Wrapper]:
    """Functions named like a fetch wrapper whose body calls ``fetch`` and handles the token.

    ``texts`` maps a source path to its text. A wrapper that mentions a 401 or a refresh renews the
    session (``renews``); one that only adds the header is still a shared helper. ``uses`` counts
    the calls to it in the other files.
    """
    found: list[Wrapper] = []
    for path, text in texts.items():
        if not is_source(path):
            continue
        spans: list[tuple[int, int, Wrapper]] = []
        for pattern in _DEF_RES:
            for match in pattern.finditer(text):
                body = _body(text, match.end())
                if not _BARE_FETCH_RE.search(body) or not _AUTH_HINT_RE.search(body):
                    continue
                start = match.start()
                wrapper = Wrapper(
                    name=match["name"],
                    path=path,
                    line=text.count("\n", 0, start) + 1,
                    renews=bool(_RENEWS_RE.search(body)),
                )
                spans.append((start, match.end() + len(body), wrapper))
        # a helper defined inside another one (the ``doFetch`` of ``authenticatedFetch``) is a part
        # of it, not a second helper
        found += [
            wrapper
            for start, end, wrapper in spans
            if not any(o_start < start and end <= o_end for o_start, o_end, _ in spans)
        ]
    unique: dict[str, Wrapper] = {}
    for wrapper in found:
        unique.setdefault(wrapper.name, wrapper)
    counted: list[Wrapper] = []
    for wrapper in unique.values():
        call = re.compile(r"(?<![\w.$])" + re.escape(wrapper.name) + r"\s*\(")
        uses = sum(
            len(call.findall(text))
            for path, text in texts.items()
            if is_source(path) and path != wrapper.path
        )
        counted.append(Wrapper(wrapper.name, wrapper.path, wrapper.line, wrapper.renews, uses))
    return sorted(counted, key=lambda w: (-w.uses, w.name))


def find_bypasses(
    texts: Mapping[str, str], wrappers: Sequence[Wrapper], *, partial: bool = False
) -> list[Bypass]:
    """Files that call ``fetch()`` with their own token handling and never call a wrapper.

    A file that defines a wrapper is left out (the wrapper itself, and the login and refresh calls
    beside it, call ``fetch`` on purpose). With ``partial``, a file that calls a wrapper in some
    places but still calls ``fetch()`` with its own token handling in others is listed too (its
    ``calls`` are the direct ones): a change that moves two calls to the wrapper and leaves six.
    """
    if not wrappers:
        return []
    defining = {w.path for w in wrappers}
    calls = [re.compile(r"(?<![\w.$])" + re.escape(w.name) + r"\s*\(") for w in wrappers]
    out: list[Bypass] = []
    for path, text in texts.items():
        if not is_source(path) or path in defining or not _AUTH_HINT_RE.search(text):
            continue
        bare = list(_BARE_FETCH_RE.finditer(text))
        uses_wrapper = any(pattern.search(text) for pattern in calls)
        if uses_wrapper and partial:
            window = _CALL_WINDOW
            own = [m for m in bare if _CALL_AUTH_RE.search(text[m.start() : m.start() + window])]
            if own:
                line = text.count("\n", 0, own[0].start()) + 1
                out.append(Bypass(path, len(own), line, partial=True))
            continue
        if not bare or uses_wrapper:
            continue
        out.append(Bypass(path, len(bare), text.count("\n", 0, bare[0].start()) + 1))
    return sorted(out, key=lambda b: (-b.calls, b.path))


def read_sources(root: Path, names: Sequence[str]) -> dict[str, str]:
    """The text of every source file in ``names`` that can be read (others are skipped)."""
    texts: dict[str, str] = {}
    for name in names:
        if not is_source(name):
            continue
        try:
            texts[name] = (root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return texts


__all__ = [
    "Bypass",
    "Wrapper",
    "find_bypasses",
    "find_wrappers",
    "is_source",
    "read_sources",
]
