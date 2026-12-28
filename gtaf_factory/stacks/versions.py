"""Which version of a tool an image is built with, and the layers that version needs.

A repository says which Node, Python, Flutter, Java or Gradle it is made for (``.nvmrc``,
``.python-version``, ``.fvmrc``, the Gradle wrapper, ``engines``, ``requires-python``). The stack
detector reads those into ``StackComponent.version_pins``; this module turns a pin into a version
the registry can build (``VersionSpec``) and fills the ``{{pin}}`` placeholders of a toolchain's
layer with it.

Two kinds of pin are told apart by the file they came from. A version file (``.nvmrc``,
``.fvmrc``, ``gradle-wrapper.properties``) names the version the project runs on: it is matched
exactly. A manifest constraint (``engines.node: ">=18"``, ``requires-python = ">=3.10"``) names the
oldest version the project accepts: the default is used when it is new enough.

Pure functions: no files, no Docker.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from gtaf_factory.stacks.spec import (
    IMAGE_RE,
    PLACEHOLDER_RE,
    VERSION_RE,
    BundleSpec,
    ImageLayer,
    ToolchainSpec,
    VersionSpec,
)

#: Files whose version is the one the project runs on (not a lower bound).
EXACT_SOURCES = frozenset(
    {
        ".nvmrc",
        ".node-version",
        ".python-version",
        ".tool-versions",
        ".fvmrc",
        "fvm_config.json",
        "gradle-wrapper.properties",
        ".java-version",
        "rust-toolchain",
        "rust-toolchain.toml",
        "global.json",
        ".ruby-version",
        ".php-version",
    }
)


#: Flutter stable release (major.minor) and the Dart SDK it ships with, oldest first. A pubspec
#: that asks for a Dart SDK but names no Flutter version gets the oldest Flutter that has it.
FLUTTER_DART: tuple[tuple[str, str], ...] = (
    ("3.10", "3.0"),
    ("3.13", "3.1"),
    ("3.16", "3.2"),
    ("3.19", "3.3"),
    ("3.22", "3.4"),
    ("3.24", "3.5"),
    ("3.27", "3.6"),
    ("3.29", "3.7"),
    ("3.32", "3.8"),
    ("3.35", "3.9"),
    ("3.38", "3.10"),
    ("3.41", "3.11"),
    ("3.44", "3.12"),
    ("3.47", "3.13"),
    ("3.50", "3.14"),
)


class VersionError(ValueError):
    """A layer cannot be built at the chosen versions."""


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _prefix(version: str, match: str) -> tuple[int, ...]:
    parts = _key(version)
    if match == "major":
        return parts[:1]
    if match == "minor":
        return parts[:2]
    return parts


def is_exact_source(source: str | None) -> bool:
    if not source:
        return False
    return source.rsplit("/", 1)[-1] in EXACT_SOURCES


def choose(spec: VersionSpec, pin: str | None, *, exact: bool) -> str:
    """The version to build for a repository that pins ``pin`` (None: it says nothing)."""
    if pin is None or not VERSION_RE.fullmatch(pin):
        return spec.default
    wanted = _key(pin)
    if not spec.allowed:
        if exact:
            return pin
        return spec.default if _key(spec.default) >= wanted else pin
    if exact:
        same = [v for v in spec.allowed if _prefix(v, spec.match) == _prefix(pin, spec.match)]
        if same:
            return max(same, key=_key)
    if not exact and _key(spec.default)[: len(wanted)] >= wanted:
        return spec.default
    # The oldest allowed version the project accepts; the newest one when none is new enough.
    newer = sorted((v for v in spec.allowed if _key(v)[: len(wanted)] >= wanted), key=_key)
    return newer[0] if newer else max(spec.allowed, key=_key)


def flutter_for_dart(dart: str, default_flutter: str) -> str | None:
    """The Flutter release (``3.35``) to build for a project that needs Dart ``dart`` or newer, when
    ``default_flutter``'s own Dart is older; ``None`` when the default is enough or no known Flutter
    release has a Dart that new."""
    if not VERSION_RE.fullmatch(dart):
        return None
    dart_of = dict(FLUTTER_DART)
    default_minor = ".".join(default_flutter.split(".")[:2])
    default_dart = dart_of.get(default_minor)
    if default_dart is None or _key(default_dart) >= _key(dart)[: len(_key(default_dart))]:
        return None
    for flutter, bundled in FLUTTER_DART:
        if _key(bundled) >= _key(dart)[: len(_key(bundled))]:
            return flutter
    return None


def versions_for(
    toolchains: Iterable[ToolchainSpec],
    pins: Mapping[str, str],
    sources: Mapping[str, str],
) -> dict[str, str]:
    """``{pin: version}`` for every versioned tool of ``toolchains`` whose version is not the
    default (an empty dict: the default image's versions do)."""
    chosen: dict[str, str] = {}
    for spec in toolchains:
        for version in spec.versions:
            if version.pin in chosen:
                continue
            value = choose(
                version,
                pins.get(version.pin),
                exact=is_exact_source(sources.get(version.pin)),
            )
            if value != version.default:
                chosen[version.pin] = value
    return chosen


def fill(text: str, versions: Mapping[str, str]) -> str:
    """``text`` with every ``{{pin}}`` replaced by its version. A placeholder with no version is an
    error: an image is never built with a literal ``{{node}}`` in it."""

    def replace(match: re.Match[str]) -> str:
        pin = match.group(1)
        if pin not in versions:
            raise VersionError(f"no version for {{{{{pin}}}}}")
        return versions[pin]

    return PLACEHOLDER_RE.sub(replace, text)


def _fill_any(value: Any, versions: Mapping[str, str]) -> Any:
    if isinstance(value, str):
        return fill(value, versions)
    if isinstance(value, list):
        return [_fill_any(v, versions) for v in value]
    if isinstance(value, dict):
        return {k: _fill_any(v, versions) for k, v in value.items()}
    return value


def resolve_layer(layer: ImageLayer, versions: Mapping[str, str]) -> ImageLayer:
    """``layer`` with its placeholders filled; every image it copies from must then be pinned."""
    resolved = ImageLayer.model_validate(_fill_any(layer.model_dump(mode="json"), versions))
    for source in resolved.copy_from:
        if not re.fullmatch(IMAGE_RE, source.image):
            raise VersionError(f"{source.image!r} is not an image name at these versions")
        if "{" in source.src or "}" in source.src:
            raise VersionError(f"{source.src!r} still has a version placeholder")
    return resolved


def all_versions(spec: ToolchainSpec, chosen: Mapping[str, str]) -> dict[str, str]:
    """The version of every versioned tool of ``spec``: what ``chosen`` says, else the default."""
    return {v.pin: chosen.get(v.pin, v.default) for v in spec.versions}


def effective_layers(
    bundle: BundleSpec, toolchains: Sequence[ToolchainSpec]
) -> list[tuple[str, ImageLayer]]:
    """``(toolchain name, layer)`` in the order the Dockerfile adds them: first the layers that
    replace a built-in tool's version (Python, Node), then each toolchain's own layer followed by
    the layers its non-default versions need."""
    early: list[tuple[str, ImageLayer]] = []
    late: list[tuple[str, ImageLayer]] = []
    for spec in toolchains:
        versions = all_versions(spec, bundle.versions)
        overrides = [
            (spec.name, resolve_layer(v.layer, versions))
            for v in spec.versions
            if v.layer is not None and versions[v.pin] != v.default
        ]
        if spec.builtin:
            early += overrides
            continue
        if spec.layer is not None:
            late.append((spec.name, resolve_layer(spec.layer, versions)))
        late += overrides
    return early + late


def version_suffix(versions: Mapping[str, str]) -> str:
    """``python3-11-node20`` for ``{"python": "3.11", "node": "20"}``: part of a bundle id."""
    return "-".join(
        f"{pin}{version.replace('.', '-')}" for pin, version in sorted(versions.items())
    )


__all__ = [
    "EXACT_SOURCES",
    "VersionError",
    "all_versions",
    "FLUTTER_DART",
    "choose",
    "effective_layers",
    "flutter_for_dart",
    "fill",
    "is_exact_source",
    "resolve_layer",
    "version_suffix",
    "versions_for",
]
