"""Design tokens of a mobile app, read from its source without a model.

The web profile reads Tailwind configuration and CSS variables (``design_tokens``). A Flutter or
Android app keeps the same things elsewhere, and an agent that is not shown them invents hex values
and paddings instead of using the app's own:

* **Flutter**: ``const Color`` values and ``Color(0xFF...)`` constants, the seed of
  ``ColorScheme.fromSeed``, and spacing / radius constants (``const double kPadding = 16``);
* **Android views**: ``res/values/colors.xml`` (``<color>``), ``dimens.xml`` (``<dimen>``);
* **Jetpack Compose**: ``val Purple80 = Color(0xFFD0BCFF)`` in the theme package, and the
  ``RoundedCornerShape(N.dp)`` of the shape scale.

Each token points at its file. Bounded: a project's tokens are a screenful, not a design system
export.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from pathlib import Path

from gtaf_factory.schemas.repo_profile import DefinedToken, TokenCategory

MAX_TOKENS = 80
MAX_FILES = 40
_SKIP = re.compile(r"(?:^|/)(?:build|\.dart_tool|\.gradle|node_modules|test|androidTest)(?:/|$)")

_XML_COLOR = re.compile(r'<color\s+name="([A-Za-z0-9_.]+)"[^>]*>\s*(#[0-9A-Fa-f]{3,8})\s*</color>')
_XML_DIMEN = re.compile(
    r'<dimen\s+name="([A-Za-z0-9_.]+)"[^>]*>\s*(-?[0-9.]+(?:dp|sp|dip|px))\s*</dimen>'
)
_COMPOSE_COLOR = re.compile(
    r"\bval\s+([A-Za-z][A-Za-z0-9_]*)\s*=\s*Color\(\s*(0x[0-9A-Fa-f]{6,8})[Uu]?[Ll]?\s*\)"
)
_COMPOSE_SHAPE = re.compile(
    r"\b(extraSmall|small|medium|large|extraLarge)\s*=\s*RoundedCornerShape\(\s*([0-9.]+)\.dp\s*\)"
)
_DART_COLOR = re.compile(
    r"\b(?:static\s+)?(?:const|final)\s+(?:Color\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"
    r"(?:const\s+)?Color\(\s*(0x[0-9A-Fa-f]{6,8})\s*\)"
)
_DART_SEED = re.compile(r"seedColor:\s*(?:const\s+)?Color\(\s*(0x[0-9A-Fa-f]{6,8})\s*\)")
_DART_NUMBER = re.compile(
    r"\b(?:static\s+)?const\s+double\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*;"
)
_SPACING_NAME = re.compile(r"(?i)(pad|margin|gap|space|spacing|inset|gutter)")
_RADIUS_NAME = re.compile(r"(?i)(radius|corner|rounded)")


def _token(
    category: TokenCategory, name: str, value: str, path: str, theme_key: str = ""
) -> DefinedToken:
    return DefinedToken(
        category=category, theme_key=theme_key, name=name, value=value, source_path=path
    )


def _android(path: str, text: str) -> list[DefinedToken]:
    found = [_token("color", n, v, path, "android:color") for n, v in _XML_COLOR.findall(text)]
    found += [
        _token("radius" if _RADIUS_NAME.search(n) else "spacing", n, v, path, "android:dimen")
        for n, v in _XML_DIMEN.findall(text)
    ]
    return found


def _compose(path: str, text: str) -> list[DefinedToken]:
    found = [_token("color", n, v, path, "compose:color") for n, v in _COMPOSE_COLOR.findall(text)]
    found += [
        _token("radius", f"shapes.{n}", f"{v}dp", path, "compose:shape")
        for n, v in _COMPOSE_SHAPE.findall(text)
    ]
    return found


def _dart(path: str, text: str) -> list[DefinedToken]:
    found = [_token("color", n, v, path, "flutter:color") for n, v in _DART_COLOR.findall(text)]
    found += [
        _token("color", "seedColor", v, path, "flutter:colorScheme")
        for v in _DART_SEED.findall(text)
    ]
    for name, value in _DART_NUMBER.findall(text):
        if _RADIUS_NAME.search(name):
            found.append(_token("radius", name, value, path, "flutter:radius"))
        elif _SPACING_NAME.search(name):
            found.append(_token("spacing", name, value, path, "flutter:spacing"))
    return found


def mobile_tokens(
    root: Path, names: Sequence[str], read: Callable[[Path, str], str | None]
) -> list[DefinedToken]:
    """The Flutter, Android view and Compose tokens among the repository's files (``names``)."""
    found: list[DefinedToken] = []
    seen: set[tuple[str, str]] = set()
    files = [
        n
        for n in names
        if not _SKIP.search(n)
        and (
            n.endswith(".dart")
            or n.endswith(("/colors.xml", "/dimens.xml"))
            or (n.endswith(".kt") and re.search(r"(?i)/(theme|ui)/", n))
        )
    ]
    for name in sorted(
        files, key=lambda n: (not re.search(r"(?i)(theme|color|style|dimen|shape)", n), n)
    )[:MAX_FILES]:
        text = read(root, name)
        if text is None:
            continue
        if name.endswith(".xml"):
            tokens = _android(name, text)
        elif name.endswith(".kt"):
            tokens = _compose(name, text)
        else:
            tokens = _dart(name, text)
        for token in tokens:
            key = (token.theme_key, token.name)
            if key not in seen:
                seen.add(key)
                found.append(token)
        if len(found) >= MAX_TOKENS:
            break
    return found[:MAX_TOKENS]


__all__ = ["MAX_TOKENS", "mobile_tokens"]
