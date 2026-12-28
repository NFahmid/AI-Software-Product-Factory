"""Which theme entry a utility class draws on, and whether the project defines it.

Standard library only (see ``classes``). ``bg-primary-6`` draws on ``colors.primary-6``,
``rounded-sm`` on ``borderRadius.sm``, ``text-xl`` on ``fontSize.xl``. With the tokens a project
defines (``gtaf_factory.agents.repo_profile.design_tokens``), a class can then be told apart as: a project token,
a project token whose value is broken (it points at a CSS variable nobody defines), a Tailwind
default, or nothing at all.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from .classes import COLOR_PREFIX, TEXT_SIZES

#: Theme keys a token can belong to, and the token category each one is.
THEME_CATEGORIES: dict[str, str] = {
    "colors": "color",
    "fontFamily": "typography",
    "fontSize": "typography",
    "fontWeight": "typography",
    "borderRadius": "radius",
    "boxShadow": "shadow",
    "screens": "breakpoint",
    "spacing": "spacing",
}

#: What Tailwind ships, for telling "a default the project never chose" from "no such class".
DEFAULT_COLORS = frozenset(
    {
        "slate",
        "gray",
        "zinc",
        "neutral",
        "stone",
        "red",
        "orange",
        "amber",
        "yellow",
        "lime",
        "green",
        "emerald",
        "teal",
        "cyan",
        "sky",
        "blue",
        "indigo",
        "violet",
        "purple",
        "fuchsia",
        "pink",
        "rose",
        "black",
        "white",
        "transparent",
        "current",
        "inherit",
    }
)
DEFAULTS: dict[str, frozenset[str]] = {
    "borderRadius": frozenset({"none", "sm", "DEFAULT", "md", "lg", "xl", "2xl", "3xl", "full"}),
    "boxShadow": frozenset({"sm", "DEFAULT", "md", "lg", "xl", "2xl", "inner", "none"}),
    "fontSize": TEXT_SIZES,
    "fontFamily": frozenset({"sans", "serif", "mono"}),
    "fontWeight": frozenset(
        {
            "thin",
            "extralight",
            "light",
            "normal",
            "medium",
            "semibold",
            "bold",
            "extrabold",
            "black",
        }
    ),
    "screens": frozenset({"sm", "md", "lg", "xl", "2xl"}),
}

_RADIUS = re.compile(r"^rounded(?:-(?:t|r|b|l|tl|tr|br|bl|s|e|ss|se|es|ee))?(?:-(.+))?$")
_SHADOW = re.compile(r"^shadow(?:-(.+))?$")
_TEXT_SIZE = re.compile(r"^text-(xs|sm|base|lg|xl|[2-9]xl)$")
_FONT = re.compile(r"^font-([a-z][\w-]*)$")
_SPACING = re.compile(
    r"^-?(?:p|px|py|pt|pb|pl|pr|ps|pe|m|mx|my|mt|mb|ml|mr|ms|me|gap|gap-x|gap-y|space-x|space-y|"
    r"inset|inset-x|inset-y|top|bottom|left|right)-(.+)$"
)
_SHADOW_SIZES = DEFAULTS["boxShadow"] - {"DEFAULT"}

#: Tailwind's default spacing scale: ``p-4``, ``w-10``, ``mt-0.5``.
SPACING_STEPS = frozenset(
    "0 px 0.5 1 1.5 2 2.5 3 3.5 4 5 6 7 8 9 10 11 12 14 16 20 24 28 32 36 40 44 48 52 56 60 64 "
    "72 80 96".split()
)
_FRACTIONS = frozenset(
    f"{part}/{whole}" for whole in (2, 3, 4, 5, 6, 12) for part in range(1, whole)
)
_BOX = frozenset({"auto", "full", "screen", "min", "max", "fit"})
_INSET = _FRACTIONS | {"auto", "full"}
_MAX_WIDTHS = frozenset(
    "0 none xs sm md lg xl 2xl 3xl 4xl 5xl 6xl 7xl full min max fit prose screen-sm screen-md "
    "screen-lg screen-xl screen-2xl".split()
)
#: ``(prefixes, the values each takes, may be negative)``. Only what every Tailwind 3 release has.
_SIZE_SCALES: tuple[tuple[str, frozenset[str], bool], ...] = (
    ("p px py pt pr pb pl ps pe gap gap-x gap-y", SPACING_STEPS, False),
    ("m mx my mt mr mb ml ms me", SPACING_STEPS | {"auto"}, True),
    ("space-x space-y", SPACING_STEPS, True),
    ("inset inset-x inset-y top right bottom left start end", SPACING_STEPS | _INSET, True),
    ("w h", SPACING_STEPS | _FRACTIONS | _BOX, False),
    ("basis", SPACING_STEPS | _INSET, False),
    ("min-w", frozenset({"0", "full", "min", "max", "fit"}), False),
    ("min-h", frozenset({"0", "full", "screen"}), False),
    ("max-w", _MAX_WIDTHS, False),
    ("max-h", SPACING_STEPS | (_BOX - {"auto"}) | {"none"}, False),
)
_SIZES: dict[str, tuple[frozenset[str], bool]] = {
    prefix: (values, negative)
    for prefixes, values, negative in _SIZE_SCALES
    for prefix in prefixes.split()
}


def theme_ref(utility: str) -> tuple[str, str] | None:
    """``(theme_key, name)`` the utility draws on, or None (layout, motion, arbitrary values ...).

    ``font-x`` is reported as ``fontWeight`` when ``x`` is a weight name and ``fontFamily``
    otherwise; ``shadow-x`` as a colour when ``x`` is not a shadow size.
    """
    base = utility.lstrip("-")
    if "[" in base:
        return None
    match = _RADIUS.match(base)
    if match:
        return "borderRadius", match.group(1) or "DEFAULT"
    match = _SHADOW.match(base)
    if match and (match.group(1) is None or match.group(1) in _SHADOW_SIZES):
        return "boxShadow", match.group(1) or "DEFAULT"
    match = _TEXT_SIZE.match(base)
    if match:
        return "fontSize", match.group(1)
    match = _FONT.match(base)
    if match:
        name = match.group(1)
        return ("fontWeight" if name in DEFAULTS["fontWeight"] else "fontFamily"), name
    match = COLOR_PREFIX.match(base)
    if match and not match.group(2).isdigit():
        name = match.group(2) + (match.group(3) or "")
        return "colors", name
    match = _SPACING.match(base)
    if match:
        return "spacing", match.group(1)
    return None


def is_default(theme_key: str, name: str) -> bool:
    """True when Tailwind itself provides ``name`` under ``theme_key``."""
    if theme_key == "colors":
        return name.split("-", 1)[0] in DEFAULT_COLORS
    if theme_key == "spacing":
        return bool(re.fullmatch(r"(\d+(\.5)?|px|full|auto|screen|min|max|fit|\d+/\d+)", name))
    return name in DEFAULTS.get(theme_key, frozenset())


def is_default_size(utility: str) -> bool:
    """True for a spacing or sizing class on Tailwind's default scale (``w-10``, ``-mt-1``)."""
    base = utility.removeprefix("-")
    negative = base != utility
    # the longest prefix wins: ``max-w-md`` is ``max-w``, ``gap-x-2`` is ``gap-x``
    for cut in sorted((i for i, char in enumerate(base) if char == "-"), reverse=True):
        scale = _SIZES.get(base[:cut])
        if scale is None:
            continue
        values, may_be_negative = scale
        value = base[cut + 1 :]
        return value in values and (not negative or (may_be_negative and value != "auto"))
    return False


def token_index(
    tokens: Iterable[Mapping[str, object]],
) -> dict[tuple[str, str], Mapping[str, object]]:
    """Tokens keyed by ``(theme_key, name)``; tokens without a theme key are left out."""
    index: dict[tuple[str, str], Mapping[str, object]] = {}
    for token in tokens:
        key = token.get("theme_key")
        name = token.get("name")
        if isinstance(key, str) and key and isinstance(name, str):
            index[(key, name)] = token
    return index


def lookup(
    utility: str, index: Mapping[tuple[str, str], Mapping[str, object]]
) -> tuple[tuple[str, str] | None, Mapping[str, object] | None]:
    """``(theme_ref, token)``: what the utility draws on and the project token for it, if any.

    A colour without a shade (``bg-primary``) is the scale's ``DEFAULT`` entry.
    """
    ref = theme_ref(utility)
    if ref is None:
        return None, None
    token = index.get(ref)
    if token is None and ref[0] == "colors":
        token = index.get((ref[0], f"{ref[1]}-DEFAULT"))
    return ref, token


__all__ = [
    "DEFAULTS",
    "DEFAULT_COLORS",
    "SPACING_STEPS",
    "THEME_CATEGORIES",
    "is_default",
    "is_default_size",
    "lookup",
    "theme_ref",
    "token_index",
]
