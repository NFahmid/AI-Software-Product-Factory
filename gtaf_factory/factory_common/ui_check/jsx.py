"""A small, forgiving JSX reader: elements, their classes, how they nest, and a page's shell.

Standard library only (see ``classes``). It is not a parser: it finds ``<Tag ...>`` openings,
``</Tag>`` closings and ``/>`` ends with a scanner that respects strings and ``{...}`` expressions
inside a tag, and keeps a stack for nesting. That is enough to answer the questions that decide
whether new markup looks native: what classes a heading or a link carries here, which component
wraps every page, what a ``Link`` usually contains. Wrong guesses on odd code only cost precision;
nothing here is executed.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field

from .classes import class_chunks, split_chunk

_OPEN = re.compile(r"<(/?)([A-Za-z][\w.\-]*)?(?=[\s/>])|<(/?)>")
_BRACE_CLASS = re.compile(r"""\bclass(?:Name)?\s*=\s*\{\s*["']([^"']*)["']\s*\}""")
_DEFAULT_FN = re.compile(r"export\s+default\s+(?:async\s+)?function\s+([A-Za-z_]\w*)")
_DEFAULT_NAME = re.compile(r"export\s+default\s+(?:React\.memo\()?([A-Z]\w*)\)?\s*;?\s*$", re.M)
_FRAGMENTS = {"", "Fragment", "React.Fragment"}
#: Tags that never shape how a page looks (head / SEO / providers rendering nothing visible).
_INVISIBLE = {"Head", "NextSeo", "Seo", "SEO", "Script", "Meta", "title", "meta", "link", "style"}


@dataclass
class Element:
    tag: str
    line: int
    start: int
    end: int
    attrs: str
    self_closing: bool
    parent: int | None
    depth: int
    classes: list[str] = field(default_factory=list)
    children: list[int] = field(default_factory=list)

    @property
    def class_string(self) -> str:
        return " ".join(self.classes)


def _line_starts(text: str) -> list[int]:
    return [0] + [i + 1 for i, ch in enumerate(text) if ch == "\n"]


def _tag_end(text: str, pos: int) -> tuple[int, bool] | None:
    """Index just after the ``>`` that closes the opening tag at ``pos``, and whether it was ``/>``.

    Strings and ``{...}`` expressions (which may hold ``>``) are skipped; None when no end is found
    in a reasonable distance (the ``<`` was a comparison, a generic, or text).
    """
    depth = 0
    quote = ""
    i = pos
    limit = min(len(text), pos + 4000)
    while i < limit:
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "\"'`":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0 and ch == ">":
            return i + 1, text[i - 1] == "/"
        elif depth == 0 and ch == "<" and i > pos:
            return None
        i += 1
    return None


def _classes(attrs: str) -> list[str]:
    chunks = class_chunks(attrs) + [m.group(1) for m in _BRACE_CLASS.finditer(attrs)]
    out: list[str] = []
    for chunk in chunks:
        for token in split_chunk(chunk):
            if token not in out:
                out.append(token)
    return out


def scan(text: str) -> list[Element]:
    """Every JSX element in ``text``, in source order, with parent links."""
    starts = _line_starts(text)
    elements: list[Element] = []
    stack: list[int] = []
    pos = 0
    while True:
        match = _OPEN.search(text, pos)
        if match is None:
            break
        pos = match.end()
        before = text[match.start() - 1] if match.start() else "\n"
        if before.isalnum() or before in "_$)]":  # a < b, Array<string>, f()<x
            continue
        closing = bool(match.group(1) or match.group(3))
        tag = match.group(2) or ""
        if closing:
            # pop to the nearest open element with the same tag (forgiving on stray closings)
            for k in range(len(stack) - 1, -1, -1):
                if elements[stack[k]].tag == tag:
                    del stack[k:]
                    break
            end = text.find(">", match.end())
            pos = end + 1 if end != -1 else match.end()
            continue
        if match.group(3) is not None or (match.group(0) == "<>"):
            found: tuple[int, bool] | None = (match.end(), False)
        else:
            found = _tag_end(text, match.end())
        if found is None:
            continue
        end, self_closing = found
        attrs = text[match.end() : end - (2 if self_closing else 1)]
        parent = stack[-1] if stack else None
        element = Element(
            tag=tag,
            line=bisect.bisect_right(starts, match.start()),
            start=match.start(),
            end=end,
            attrs=attrs,
            self_closing=self_closing,
            parent=parent,
            depth=len(stack),
            classes=_classes(attrs),
        )
        elements.append(element)
        index = len(elements) - 1
        if parent is not None:
            elements[parent].children.append(index)
        if not self_closing:
            stack.append(index)
        pos = end
    return elements


def _default_component_start(text: str) -> int:
    """Where the default-exported component is declared (0 when it cannot be told)."""
    match = _DEFAULT_FN.search(text)
    if match:
        return match.start()
    match = _DEFAULT_NAME.search(text)
    if match:
        name = re.escape(match.group(1))
        decl = re.search(rf"(?:const|let|function|class)\s+{name}\b", text)
        if decl:
            return decl.start()
    return 0


def _size(elements: list[Element], index: int) -> int:
    """How many elements the subtree rooted at ``index`` holds."""
    return 1 + sum(_size(elements, c) for c in elements[index].children)


def _transparent(element: Element) -> bool:
    """A wrapper that adds nothing to the look: a fragment, or a bare ``<div>``."""
    return element.tag in _FRAGMENTS or (element.tag == "div" and not element.attrs.strip())


def page_shell_index(text: str, elements: list[Element] | None = None) -> int | None:
    """Index of the element a page's markup is wrapped in, or None.

    The largest top-level tree of the default-exported component (an early ``return <Loading/>``
    is smaller than the page itself), with fragments and bare ``<div>`` wrappers unwrapped and
    head / SEO elements skipped.
    """
    elements = scan(text) if elements is None else elements
    if not elements:
        return None
    start = _default_component_start(text)
    roots = [i for i, e in enumerate(elements) if e.parent is None and e.start >= start]
    roots = roots or [i for i, e in enumerate(elements) if e.parent is None]
    if not roots:
        return None
    index: int | None = max(roots, key=lambda i: (_size(elements, i), -i))
    while index is not None:
        element = elements[index]
        if not _transparent(element):
            return index
        visible = [c for c in element.children if elements[c].tag not in _INVISIBLE]
        wrappers = [
            c for c in visible if not (elements[c].self_closing and elements[c].tag[:1].isupper())
        ]
        chosen = wrappers or visible
        index = max(chosen, key=lambda c: (_size(elements, c), -c)) if chosen else None
    return None


def page_shell(text: str, elements: list[Element] | None = None) -> str | None:
    """The element a page's markup is wrapped in (``Layout``, ``main``, ``div`` ...), or None."""
    elements = scan(text) if elements is None else elements
    index = page_shell_index(text, elements)
    return elements[index].tag if index is not None else None


def first_child_tag(elements: list[Element], index: int) -> str | None:
    """The tag of the first element directly inside ``elements[index]``, if any."""
    children = elements[index].children
    return elements[children[0]].tag if children else None


__all__ = ["Element", "first_child_tag", "page_shell", "page_shell_index", "scan"]
