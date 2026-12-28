"""The existing files closest to a story: what a new change should be built like.

"Look like the rest of the project" is easiest to meet by copying the nearest sibling: a new page
built like the page next to it, a link built like the links already there. The style guide says
what the project does in general; this module picks, for one story, the few existing pages and
components to imitate, deterministically (no model), from the profile's UI index:

1. files the story or design names (a path, a route such as ``/404``, a component name) and the
   files the design itself chose (``ui_consistency.reference_files``), in that order;
2. files whose path, route, headings and imported components share the story's words (a small
   BM25 over the UI index);
3. structure: for a story about a page, a complete page wrapped in the shell most pages use, and
   the shell component itself; the components the design builds with.

The result is the same for the Design agent (which records its choice in the design), the
Engineer and the Reviewer: everyone compares against the same files.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MAX_REFERENCES = 5
REFERENCE_FILE_MAX_CHARS = 6_000
_WORD = re.compile(r"[a-z][a-z0-9]+|\d{3}")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_STOP = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "into",
    "when",
    "then",
    "should",
    "must",
    "can",
    "user",
    "users",
    "want",
    "able",
    "will",
    "are",
    "has",
    "have",
    "not",
    "all",
    "any",
    "each",
    "new",
    "add",
    "show",
    "shows",
    "shown",
    "see",
    "use",
    "using",
    "given",
    "jsx",
    "tsx",
    "index",
    "pages",
    "components",
    "src",
    "app",
}
_PAGE_WORDS = {"page", "pages", "screen", "route", "url", "view", "404", "500", "landing", "home"}
#: Words for a control, and the element kinds that build it.
_CONTROL_WORDS = {
    "link": ("a", "Link"),
    "links": ("a", "Link"),
    "button": ("button", "Button"),
    "buttons": ("button", "Button"),
    "image": ("img", "Image"),
    "images": ("img", "Image"),
    "input": ("input",),
    "field": ("input",),
    "dropdown": ("select",),
    "select": ("select",),
}


@dataclass(frozen=True)
class ReferenceChoice:
    path: str
    reason: str
    score: float


def _words(text: str) -> list[str]:
    text = _CAMEL.sub(" ", text)
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


def story_text(story: Mapping[str, Any] | None, design: Mapping[str, Any] | None = None) -> str:
    """The words a story (and its design, when there is one) is about."""
    parts: list[str] = []
    for key in ("title", "i_want", "so_that", "description"):
        value = (story or {}).get(key)
        if isinstance(value, str):
            parts.append(value)
    for criterion in (story or {}).get("acceptance_criteria") or []:
        parts.append(str(criterion))
    if design:
        parts.append(str(design.get("feature_overview", "")))
        for component in design.get("components") or []:
            if isinstance(component, Mapping):
                parts.append(str(component.get("name", "")))
                parts.append(str(component.get("purpose", "")))
    return "\n".join(parts)


def _entry_terms(entry: Mapping[str, Any]) -> list[str]:
    terms = _words(str(entry.get("path", "")).replace("/", " ").replace("[", " "))
    terms += _words(str(entry.get("route") or ""))
    for heading in entry.get("headings") or []:
        terms += _words(str(heading))
    for name in entry.get("imports") or []:
        terms += _words(str(name))
    return terms


def _component_name(path: str) -> str:
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return "".join(p.capitalize() for p in re.split(r"[-_.]", stem) if p)


def _mentions(entry: Mapping[str, Any], text: str, lowered: str) -> str | None:
    path = str(entry.get("path", ""))
    route = entry.get("route")
    if path and path.lower() in lowered:
        return f"named in the story/design ({path})"
    if (
        isinstance(route, str)
        and route not in ("/", "")
        and re.search(rf"(?<![\w/]){re.escape(route.lower())}(?![\w/])", lowered)
    ):
        return f"serves the route {route} the story is about"
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if re.fullmatch(r"\d{3}", stem) and re.search(rf"\b{stem}\b", text):
        return f"the {stem} page the story is about"
    if entry.get("kind") != "page":
        name = _component_name(path)
        if len(name) > 3 and re.search(rf"\b{re.escape(name)}\b", text):
            return f"the {name} component the story/design names"
    return None


def select_references(
    style: Mapping[str, Any],
    text: str,
    *,
    chosen: Sequence[str] = (),
    build_with: Sequence[str] = (),
    limit: int = MAX_REFERENCES,
) -> list[ReferenceChoice]:
    """The existing files to build a story like, best first.

    ``style`` is the profile's style facts (``StyleFacts.model_dump()``), ``text`` what the story
    is about (``story_text``). ``chosen`` are paths the design picked; ``build_with`` component
    paths the design builds elements with. Both are kept first when they exist in the index.
    """
    index: list[Mapping[str, Any]] = list(style.get("ui_index") or [])
    by_path = {str(e.get("path")): e for e in index}
    lowered = text.lower()
    picked: dict[str, ReferenceChoice] = {}

    def add(path: str, reason: str, score: float) -> None:
        if path in by_path and path not in picked and len(picked) < limit:
            picked[path] = ReferenceChoice(path=path, reason=reason, score=round(score, 3))

    for path in chosen:
        add(path, "chosen by the design", 100.0)
    for entry in index:
        reason = _mentions(entry, text, lowered)
        if reason:
            add(str(entry["path"]), reason, 50.0)
    for path in build_with:
        add(path, "the design builds an element with it", 40.0)
    _add_control_examples(style, set(_words(text)), add)

    # similarity: BM25-lite over the index
    query = Counter(_words(text))
    docs = {str(e["path"]): Counter(_entry_terms(e)) for e in index}
    df: Counter[str] = Counter()
    for terms in docs.values():
        df.update(set(terms))
    n = max(1, len(docs))
    shell = (style.get("page_shell") or {}).get("shell")
    about_page = bool(_PAGE_WORDS & set(query)) or any(
        str(e.get("route") or "") and str(e["path"]) in picked for e in index
    )
    scored: list[tuple[float, str, str]] = []
    for path, terms in docs.items():
        entry = by_path[path]
        score = 0.0
        shared = []
        for word in query:
            tf = terms.get(word, 0)
            if tf:
                idf = math.log(1 + (n - df[word] + 0.5) / (df[word] + 0.5))
                score += idf * tf / (tf + 1.0)
                shared.append(word)
        if about_page and entry.get("kind") == "page":
            score += 0.6
            if shell and entry.get("shell") == shell:
                score += 0.6  # a page built the way most pages are
            if "[" in str(entry.get("route") or ""):
                score -= 0.1  # a static page is the better example (and renders without params)
        if score > 0:
            reason = (
                f"similar: shares {', '.join(sorted(shared)[:4])}"
                if shared
                else f"a page wrapped in {shell}, like most pages"
                if shell and entry.get("shell") == shell
                else "a page of this project"
            )
            scored.append((score - int(entry.get("chars") or 0) / 200_000, path, reason))
    scored.sort(key=lambda t: (-t[0], t[1]))

    pages_wanted = 2 if about_page else 1
    for score, path, reason in scored:
        if sum(1 for p in picked if by_path[p].get("kind") == "page") >= pages_wanted:
            break
        if by_path[path].get("kind") == "page":
            add(path, reason, score)
    if about_page and shell:
        shell_path = next(
            (
                str(e["path"])
                for e in index
                if e.get("kind") != "page" and _component_name(str(e["path"])) == shell
            ),
            (style.get("page_shell") or {}).get("path"),
        )
        if shell_path:
            add(str(shell_path), f"the {shell} shell most pages are wrapped in", 1.0)
    for score, path, reason in scored:
        add(path, reason, score)
    return list(picked.values())


def _add_control_examples(
    style: Mapping[str, Any], words: set[str], add: Callable[[str, str, float], None]
) -> None:
    """For each control the story mentions, the file that shows how the project builds it with
    one of its own components (``Button`` wrapping an ``<a>``), and that component."""
    components: dict[str, str] = {}
    for component in style.get("components") or []:  # most imported first: it wins a shared name
        components.setdefault(str(component.get("name")), str(component.get("path")))
    seen: set[tuple[str, ...]] = set()
    for word in sorted(words):
        kinds = _CONTROL_WORDS.get(word)
        if kinds is None or kinds in seen:
            continue
        seen.add(kinds)
        for pattern in style.get("compositions") or []:
            parent, child = str(pattern.get("parent")), str(pattern.get("child"))
            other = child if parent in kinds else parent if child in kinds else None
            if other is None or other not in components:
                continue
            example = str(pattern.get("example", "")).rsplit(":", 1)[0]
            add(example, f"builds a {word} as {parent} > {child} ({pattern['example']})", 30.0)
            # the component that example file actually imports under that name
            used = next(
                (
                    str(site.get("component_path"))
                    for site in style.get("call_sites") or []
                    if site.get("path") == example
                    and site.get("component") == other
                    and site.get("component_path")
                ),
                components[other],
            )
            add(used, f"the {other} component the project builds {word}s with", 29.0)
            break


def render_references(
    choices: Iterable[ReferenceChoice],
    read: Callable[[str], str | None],
    max_chars: int,
    *,
    file_max_chars: int = REFERENCE_FILE_MAX_CHARS,
) -> str:
    """The chosen files verbatim, each labelled with why it was chosen, within ``max_chars``."""
    blocks: list[str] = []
    used = 0
    for choice in choices:
        text = read(choice.path)
        if text is None:
            continue
        room = min(file_max_chars, max_chars - used - 120)
        if room < 400:
            break
        body = text if len(text) <= room else text[:room].rstrip() + "\n[cut short: open the file]"
        block = (
            f"#### {choice.path} ({choice.reason})\n--- begin {choice.path} ---\n{body}\n"
            f"--- end {choice.path} ---"
        )
        blocks.append(block)
        used += len(block) + 2
    return "\n\n".join(blocks)


def profile_reader(style: Mapping[str, Any]) -> Callable[[str], str | None]:
    """Read a file's text from the profile's stored UI sources (the pinned commit)."""
    sources = {str(s["path"]): str(s["text"]) for s in style.get("ui_sources") or []}
    return sources.get


__all__ = [
    "MAX_REFERENCES",
    "ReferenceChoice",
    "profile_reader",
    "render_references",
    "select_references",
    "story_text",
]
