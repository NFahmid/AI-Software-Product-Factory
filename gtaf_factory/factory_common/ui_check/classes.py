"""Reading utility classes out of UI source text, and sorting them into kinds.

Standard library only: the same module runs on the host (profiling, the CI gate) and inside the
coding sandbox (the Engineer's self-check), so the class a change writes is read by exactly the code
that measured the classes the project already uses.
"""

from __future__ import annotations

import re

#: Responsive prefixes Tailwind ships with.
BREAKPOINTS = frozenset({"sm", "md", "lg", "xl", "2xl"})
#: Interaction and state variants worth counting.
STATES = frozenset(
    {
        "hover",
        "focus",
        "active",
        "disabled",
        "focus-visible",
        "focus-within",
        "group-hover",
        "dark",
        "first",
        "last",
        "odd",
        "even",
        "visited",
        "checked",
        "placeholder",
        "peer-focus",
        "aria-expanded",
        "aria-selected",
    }
)
TEXT_SIZES = frozenset(
    {"xs", "sm", "base", "lg", "xl", "2xl", "3xl", "4xl", "5xl", "6xl", "7xl", "8xl", "9xl"}
)
_NON_COLOR = TEXT_SIZES | {
    "left",
    "center",
    "right",
    "justify",
    "start",
    "end",
    "none",
    "clip",
    "wrap",
    "nowrap",
    "balance",
    "pretty",
    "ellipsis",
    "t",
    "b",
    "l",
    "r",
    "x",
    "y",
    "s",
    "e",
    "solid",
    "dashed",
    "dotted",
    "double",
    "hidden",
    "collapse",
    "separate",
    "spacing",
    "opacity",
    "offset",
    "inherit",
    "current",
    "transparent",
    "auto",
    "cover",
    "contain",
    "fixed",
    "local",
    "scroll",
    "repeat",
    "no",
    "top",
    "bottom",
}
#: ``<prefix>-<colour>[-<shade>][/<opacity>]``: the utilities that carry a colour.
COLOR_PREFIX = re.compile(
    r"^(text|bg|border|ring|fill|stroke|divide|outline|decoration|placeholder|caret|accent|"
    r"from|via|to|shadow)-([a-z][a-z0-9]*)(-[a-z0-9]+)?(/\d+)?$"
)
_FAMILIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "typography",
        re.compile(
            r"^(font-|leading-|tracking-|italic$|uppercase$|lowercase$|capitalize$|underline$|"
            r"no-underline$|truncate$|line-clamp-|whitespace-|break-|antialiased$|list-|"
            r"text-(xs|sm|base|lg|xl|[2-9]xl|left|center|right|justify|start|end|ellipsis|"
            r"clip|wrap|nowrap|balance|pretty)$)"
        ),
    ),
    (
        "spacing",
        re.compile(
            r"^-?(p|px|py|pt|pb|pl|pr|ps|pe|m|mx|my|mt|mb|ml|mr|ms|me|gap|gap-x|gap-y|space-x|"
            r"space-y|inset|inset-x|inset-y|top|bottom|left|right)-"
        ),
    ),
    ("sizing", re.compile(r"^(w|h|min-w|min-h|max-w|max-h|size|basis|aspect|grow|shrink)(-|$)")),
    ("radius", re.compile(r"^rounded")),
    ("shadow", re.compile(r"^shadow")),
    ("border", re.compile(r"^border($|-[0-9trblxyse])")),
    ("focus", re.compile(r"^(ring($|-)|outline($|-))")),
    (
        "layout",
        re.compile(
            r"^(flex|grid|block|inline|hidden|absolute|relative|fixed|sticky|items-|justify-|"
            r"content-|self-|place-|col-|row-|order-|overflow|z-|container|object-|float|clear|"
            r"columns|mx-auto|m-auto|contents)"
        ),
    ),
    (
        "motion",
        re.compile(
            r"^(transition|duration|ease|delay|animate|transform|scale|rotate|translate|"
            r"cursor|pointer-events|select-|opacity|blur|backdrop)"
        ),
    ),
)
_SHADOW_SIZE = re.compile(r"shadow(-(sm|md|lg|xl|2xl|inner|none))?")
_CLASS_TOKEN = re.compile(r"^[A-Za-z0-9_:\[\]\.\-/%!#()=,&>]+$")

CLASS_ATTR = re.compile(
    r"""\b(?:className|class)\s*=\s*(?:"([^"]*)"|'([^']*)'|\{\s*`([^`]*)`\s*\})"""
)
CLASS_HELPER = re.compile(r"\b(?:cn|clsx|cva|twMerge|classNames|classnames)\s*\(([^)]*)\)")
_STRING = re.compile(r"""["'`]([^"'`\n]{1,300})["'`]""")
_TEMPLATE_EXPR = re.compile(r"\$\{[^}]*\}")
#: ``@apply a b c;`` in a stylesheet: classes the project uses through its CSS.
APPLY = re.compile(r"@apply\s+([^;{}]+);")
#: An arbitrary value: ``text-[#123]``, ``p-[13px]``, ``[mask-type:luminance]``.
ARBITRARY = re.compile(r"\[[^\]]+\]")


def split_chunk(chunk: str) -> list[str]:
    """The class names in one class string (template expressions removed)."""
    tokens: list[str] = []
    for token in _TEMPLATE_EXPR.sub(" ", chunk).split():
        if len(token) <= 60 and _CLASS_TOKEN.match(token):
            tokens.append(token)
    return tokens


def class_chunks(text: str) -> list[str]:
    """Every class string in ``text``: ``className="..."``, template literals, ``cn(...)``."""
    chunks: list[str] = []
    for match in CLASS_ATTR.finditer(text):
        chunks.append(next(g for g in match.groups() if g is not None))
    for call in CLASS_HELPER.finditer(text):
        chunks.extend(m.group(1) for m in _STRING.finditer(call.group(1)))
    return chunks


def class_tokens(text: str) -> list[str]:
    """Every class name written in ``text``."""
    tokens: list[str] = []
    for chunk in class_chunks(text):
        tokens.extend(split_chunk(chunk))
    return tokens


def apply_tokens(css: str) -> list[str]:
    """Every class a stylesheet uses through ``@apply``."""
    tokens: list[str] = []
    for match in APPLY.finditer(css):
        tokens.extend(split_chunk(match.group(1)))
    return tokens


def split_variants(token: str) -> tuple[list[str], str]:
    """``md:hover:bg-x`` -> ``(["md", "hover"], "bg-x")`` (an ``!important`` mark removed)."""
    parts = token.split(":")
    return parts[:-1], parts[-1].lstrip("!")


def utility_family(utility: str) -> str:
    """The kind of Tailwind utility ``utility`` is (variants already removed)."""
    base = utility.lstrip("-")
    if _SHADOW_SIZE.fullmatch(base):
        return "shadow"
    match = COLOR_PREFIX.match(base)
    if match and match.group(2) not in _NON_COLOR and not match.group(2).isdigit():
        return "color"
    for family, pattern in _FAMILIES:
        if pattern.match(utility) or pattern.match(base):
            return family
    return "other"


_ARBITRARY_COLOR = re.compile(
    r"^(#[0-9a-fA-F]{3,8}|(rgb|rgba|hsl|hsla|oklch|oklab|lab|lch|color)\()"
)
_ARBITRARY_LENGTH = re.compile(r"^-?[\d.]+(px|rem|em|%|vh|vw|ch|pt)?$")


def arbitrary_family(utility: str) -> str:
    """The kind of an arbitrary-value utility (``text-[#123]``: colour, ``text-[13px]``: type)."""
    match = re.match(r"^(-?[a-z][a-z0-9-]*?)-\[(.+)\]$", utility)
    if match is None:
        return "other"
    prefix, value = match.group(1), match.group(2)
    if _ARBITRARY_COLOR.match(value) or value.startswith("color:"):
        return "color"
    if prefix == "text" and _ARBITRARY_LENGTH.match(value):
        return "typography"
    if prefix.lstrip("-").startswith("rounded"):
        return "radius"
    if prefix.startswith("shadow"):
        return "shadow"
    return utility_family(f"{prefix}-4")


__all__ = [
    "ARBITRARY",
    "BREAKPOINTS",
    "COLOR_PREFIX",
    "STATES",
    "TEXT_SIZES",
    "apply_tokens",
    "arbitrary_family",
    "class_chunks",
    "class_tokens",
    "split_chunk",
    "split_variants",
    "utility_family",
]
