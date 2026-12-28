"""The design tokens a repository defines, read from its configuration without a model.

A model reading ``tailwind.config.js`` can misread a nested colour scale, or report a token whose
value points at a CSS variable nobody defines (shadcn's ``hsl(var(--primary))`` copied into a
project that never declared ``--primary``: the class compiles, the colour is invalid, the element
falls back to the browser default). This module reads the tokens deterministically:

* **Tailwind v3 config** (``tailwind.config.*``): ``theme`` and ``theme.extend`` for colours, font
  families, sizes and weights, radii, shadows, breakpoints and spacing. The file is JavaScript and
  is never run: a tolerant scanner reads its object literals (strings, numbers, nested objects);
  anything else (a function call, a ``require``) is kept as raw text and never trusted as a value.
* **Stylesheets**: CSS custom properties (``:root``, ``.dark``, ``[data-theme]``, any block),
  Tailwind v4 ``@theme`` blocks (``--color-primary``, ``--radius-lg``, ...) and SCSS ``$variables``.

A token whose value uses ``var(--x)`` for an ``--x`` no stylesheet declares is marked ``broken``:
agents are told never to use it, and the UI check rejects a change that does.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.factory_common.ui_check.tokens import THEME_CATEGORIES
from gtaf_factory.schemas.repo_profile import DefinedToken, TokenCategory

MAX_TOKENS = 200
MAX_STYLESHEETS_SCANNED = 30

_COMMENT_BLOCK = re.compile(r"/\*.*?\*/", re.S)
_COMMENT_LINE = re.compile(r"(?<![:\"'\\])//[^\n]*")
_CSS_VAR_DECL = re.compile(r"(?<![\w-])(--[A-Za-z0-9_-]+)\s*:\s*([^;{}]+);")
_CSS_VAR_USE = re.compile(r"var\(\s*(--[A-Za-z0-9_-]+)")
_SCSS_VAR = re.compile(r"^\s*(\$[A-Za-z0-9_-]+)\s*:\s*([^;]+);", re.M)
_THEME_BLOCK = re.compile(r"@theme\b[^{]*\{")
_V4_PREFIXES = (
    ("--color-", "colors"),
    ("--font-weight-", "fontWeight"),
    ("--font-", "fontFamily"),
    ("--text-", "fontSize"),
    ("--radius-", "borderRadius"),
    ("--shadow-", "boxShadow"),
    ("--breakpoint-", "screens"),
    ("--spacing-", "spacing"),
)


# ----- a tolerant reader for JavaScript object literals ----------------------------------------


class _Raw(str):
    """A value the scanner could not read as data (a call, an identifier, a spread)."""


@dataclass
class _Reader:
    text: str
    pos: int = 0
    raws: list[str] = field(default_factory=list)

    def ws(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t\r\n":
            self.pos += 1

    def peek(self) -> str:
        self.ws()
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def string(self) -> str:
        quote = self.text[self.pos]
        self.pos += 1
        out = []
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch == "\\" and self.pos + 1 < len(self.text):
                out.append(self.text[self.pos + 1])
                self.pos += 2
                continue
            self.pos += 1
            if ch == quote:
                break
            out.append(ch)
        return "".join(out)

    def key(self) -> str | None:
        ch = self.peek()
        if ch in "\"'`":
            return self.string()
        if ch == "[":  # computed key: unreadable
            return None
        match = re.compile(r"[A-Za-z0-9_$.\-]+").match(self.text, self.pos)
        if not match:
            return None
        self.pos = match.end()
        return match.group(0)

    def raw(self) -> _Raw:
        """Text up to the next ``,`` / ``}`` / ``]`` at depth 0."""
        start = self.pos
        depth = 0
        while self.pos < len(self.text):
            ch = self.text[self.pos]
            if ch in "\"'`":
                self.string()
                continue
            if ch in "([{":
                depth += 1
            elif ch in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif ch == "," and depth == 0:
                break
            self.pos += 1
        return _Raw(self.text[start : self.pos].strip())

    def value(self) -> object:
        ch = self.peek()
        if ch == "{":
            return self.obj()
        if ch == "[":
            return self.arr()
        if ch in "\"'`":
            start = self.pos
            text = self.string()
            # a string followed by more expression ("a" + b) is not a plain value
            nxt = self.peek()
            if nxt not in ",}]":
                self.pos = start
                return self.raw()
            return text
        match = re.compile(r"-?\d+(\.\d+)?(?=\s*[,}\]])").match(self.text, self.pos)
        if match:
            self.pos = match.end()
            return match.group(0)
        return self.raw()

    def arr(self) -> list[object]:
        self.pos += 1
        items: list[object] = []
        while self.peek() and self.peek() != "]":
            before = self.pos
            items.append(self.value())
            if self.peek() == ",":
                self.pos += 1
            if self.pos == before:  # nothing readable here: step over it
                self.pos += 1
        self.pos += 1
        return items

    def obj(self) -> dict[str, object]:
        self.pos += 1
        out: dict[str, object] = {}
        while True:
            ch = self.peek()
            if not ch or ch == "}":
                self.pos += 1
                return out
            before = self.pos
            if self.text.startswith("...", self.pos):
                self.raw()
            else:
                key = self.key()
                if self.peek() == ":":
                    self.pos += 1
                    value = self.value()
                    if key is not None:
                        out[key] = value
                elif self.peek() == "(":  # method shorthand: skip it
                    self.raw()
                else:  # shorthand property ({ colors }): unreadable
                    pass
            if self.peek() == ",":
                self.pos += 1
            elif self.peek() not in ("}", ""):
                self.raw()  # recover from anything unexpected
                if self.peek() == ",":
                    self.pos += 1
            if self.pos == before:  # nothing readable here: step over it
                self.pos += 1


def _strip_comments(text: str) -> str:
    return _COMMENT_LINE.sub("", _COMMENT_BLOCK.sub("", text))


def read_js_object(text: str, key: str) -> dict[str, object] | None:
    """The object literal assigned to the first ``key:`` in ``text`` (comments ignored)."""
    clean = _strip_comments(text)
    match = re.search(rf"(?<![\w$]){re.escape(key)}\s*:\s*\{{", clean)
    if match is None:
        return None
    reader = _Reader(clean, match.end() - 1)
    try:
        return reader.obj()
    except (IndexError, RecursionError):
        return None


# ----- Tailwind config --------------------------------------------------------------------------


def _flatten(prefix: str, value: object, theme_key: str) -> list[tuple[str, str]]:
    """``colors.primary.{1,DEFAULT}`` -> ``[("primary-1", ...), ("primary", ...)]``."""
    if isinstance(value, dict):
        out: list[tuple[str, str]] = []
        for key, inner in value.items():
            if key == "DEFAULT":
                name = prefix or "DEFAULT"
            else:
                name = f"{prefix}-{key}" if prefix else str(key)
            out.extend(_flatten(name, inner, theme_key))
        return out
    if isinstance(value, list):
        # fontFamily: ["Roboto", "sans-serif"]; fontSize: ["1rem", {lineHeight: ...}]
        first = next((v for v in value if isinstance(v, str)), None)
        text = (
            ", ".join(v for v in value if isinstance(v, str))
            if theme_key == "fontFamily"
            else first
        )
        return [(prefix, text)] if text is not None and prefix else []
    if isinstance(value, _Raw):
        return [(prefix, f"(code) {value[:80]}")] if prefix else []
    return [(prefix, str(value))] if prefix else []


def tailwind_tokens(text: str, source_path: str) -> list[DefinedToken]:
    """Tokens from a Tailwind v3 configuration file's ``theme`` (and ``theme.extend``)."""
    theme = read_js_object(text, "theme")
    if not theme:
        return []
    tokens: list[DefinedToken] = []
    sections: list[tuple[dict[str, object], bool]] = [(theme, True)]
    extend = theme.get("extend")
    if isinstance(extend, dict):
        sections.append((extend, False))
    for section, replaces in sections:
        for theme_key, category in THEME_CATEGORIES.items():
            value = section.get(theme_key)
            if not isinstance(value, (dict, list)):
                continue
            for name, val in _flatten("", value, theme_key):
                if not name:
                    continue
                tokens.append(
                    DefinedToken(
                        category=category,  # type: ignore[arg-type]
                        theme_key=theme_key,
                        name=name,
                        value=val[:200],
                        source_path=source_path,
                        replaces_defaults=replaces,
                    )
                )
    return tokens


# ----- stylesheets ------------------------------------------------------------------------------


def _block_body(text: str, open_brace: int) -> str:
    depth = 0
    for i in range(open_brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1 : i]
    return text[open_brace + 1 :]


def css_tokens(text: str, source_path: str) -> list[DefinedToken]:
    """CSS custom properties, Tailwind v4 ``@theme`` entries and SCSS variables in a stylesheet."""
    text = _COMMENT_BLOCK.sub("", text)
    tokens: list[DefinedToken] = []
    theme_spans = []
    for match in _THEME_BLOCK.finditer(text):
        body = _block_body(text, match.end() - 1)
        theme_spans.append(body)
        for name, value in _CSS_VAR_DECL.findall(body):
            for prefix, theme_key in _V4_PREFIXES:
                if name.startswith(prefix):
                    tokens.append(
                        DefinedToken(
                            category=THEME_CATEGORIES[theme_key],  # type: ignore[arg-type]
                            theme_key=theme_key,
                            name=name[len(prefix) :],
                            value=value.strip()[:200],
                            source_path=source_path,
                        )
                    )
                    break
    for name, value in _CSS_VAR_DECL.findall(text):
        tokens.append(
            DefinedToken(
                category=_var_category(name, value),
                theme_key="",
                name=name,
                value=value.strip()[:200],
                source_path=source_path,
            )
        )
    for name, value in _SCSS_VAR.findall(text):
        tokens.append(
            DefinedToken(
                category=_var_category(name, value),
                theme_key="",
                name=name,
                value=value.strip()[:200],
                source_path=source_path,
            )
        )
    return tokens


_COLOR_VALUE = re.compile(r"(#[0-9a-fA-F]{3,8}\b|\b(?:rgb|rgba|hsl|hsla|oklch|oklab|lab|lch)\()")


def _var_category(name: str, value: str) -> TokenCategory:
    lowered = name.lower()
    if "radius" in lowered:
        return "radius"
    if "shadow" in lowered:
        return "shadow"
    if "font" in lowered or "text" in lowered or "leading" in lowered:
        return "typography"
    if "space" in lowered or "spacing" in lowered or "gap" in lowered:
        return "spacing"
    if "breakpoint" in lowered or "screen" in lowered:
        return "breakpoint"
    if _COLOR_VALUE.search(value) or re.fullmatch(r"\s*[\d.]+\s+[\d.]+%\s+[\d.]+%\s*", value):
        return "color"  # "222 47% 11%": the shadcn hsl triple
    return "other"


def declared_css_variables(texts: Iterable[str]) -> set[str]:
    declared: set[str] = set()
    for text in texts:
        declared.update(name for name, _ in _CSS_VAR_DECL.findall(_COMMENT_BLOCK.sub("", text)))
    return declared


def mark_broken(tokens: list[DefinedToken], declared: set[str]) -> list[DefinedToken]:
    """Flag every token whose value uses ``var(--x)`` for an undeclared ``--x``."""
    out = []
    for token in tokens:
        missing = [v for v in _CSS_VAR_USE.findall(token.value) if v not in declared]
        if missing:
            token = token.model_copy(
                update={"broken": True, "broken_reason": f"{', '.join(missing)} is never declared"}
            )
        out.append(token)
    return out


def collect_defined_tokens(
    root: Path,
    tailwind_config: str | None,
    stylesheets: list[str],
    read: Callable[[Path, str], str | None],
) -> list[DefinedToken]:
    """Every token defined by the Tailwind config and the stylesheets, broken ones flagged."""
    tokens: list[DefinedToken] = []
    if tailwind_config:
        text = read(root, tailwind_config)
        if text:
            tokens.extend(tailwind_tokens(text, tailwind_config))
    sheet_texts = []
    for sheet in stylesheets[:MAX_STYLESHEETS_SCANNED]:
        text = read(root, sheet)
        if text:
            sheet_texts.append(text)
            tokens.extend(css_tokens(text, sheet))
    tokens = mark_broken(tokens, declared_css_variables(sheet_texts))
    # one entry per (theme key, name): extend wins over the base theme, later files over earlier
    unique: dict[tuple[str, str, str], DefinedToken] = {}
    for token in tokens:
        unique[(token.theme_key, token.name, "")] = token
    return list(unique.values())[:MAX_TOKENS]


__all__ = [
    "collect_defined_tokens",
    "css_tokens",
    "declared_css_variables",
    "mark_broken",
    "read_js_object",
    "tailwind_tokens",
]
