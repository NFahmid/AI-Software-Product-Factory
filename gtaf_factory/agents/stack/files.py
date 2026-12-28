"""Read-only helpers for the stack detector.

Nothing here executes anything from the repository: files are read as text and parsed as JSON,
TOML or YAML with safe loaders. Symbolic links are never followed, and a value only leaves this
module as a number, a name from a fixed vocabulary or a safe path.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

MAX_FILE_BYTES = 512 * 1024
MAX_WARNINGS = 30

_VERSION_RE = re.compile(r"\d{1,4}(?:\.\d{1,4}){0,2}")


def read_text(path: Path) -> str | None:
    """Text of a regular file (not a link) of reasonable size; else ``None``."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def json_object(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def toml_table(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError):
        return None


def yaml_mapping(text: str | None) -> dict[str, Any] | None:
    if text is None:
        return None
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def first_version(value: object) -> str | None:
    """The first ``1``, ``1.2`` or ``1.2.3`` in ``value``, whatever surrounds it (``>=20 <23`` gives
    ``20``). Only digits and dots survive, so the result cannot carry text."""
    if not isinstance(value, str):
        return None
    match = _VERSION_RE.search(value)
    return match.group(0) if match else None


def mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def dependency_names(*tables: object) -> set[str]:
    """Keys of dependency tables (``dependencies``, ``devDependencies``...), lower-cased."""
    names: set[str] = set()
    for table in tables:
        if isinstance(table, dict):
            names.update(str(key).lower() for key in table)
    return names


def join_path(directory: str, name: str) -> str:
    return name if directory == "." else f"{directory}/{name}"


@dataclass
class Pins:
    """Version pins by tool, each with the file it came from. The first source added wins."""

    versions: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)

    def add(self, tool: str, version: str | None, source: str) -> None:
        if version and tool not in self.versions:
            self.versions[tool] = version
            self.sources[tool] = source


@dataclass
class Scan:
    """State shared by all directories of one detection run."""

    root: Path
    warnings: list[str] = field(default_factory=list)
    #: ``(toolchain, directory)`` of multi-module roots (Maven parent, Gradle settings, Cargo
    #: workspace).
    aggregators: set[tuple[str, str]] = field(default_factory=set)
    #: Directories holding a .NET solution file but no project file.
    solution_dirs: list[DirContext] = field(default_factory=list)

    def warn(self, message: str) -> None:
        if message not in self.warnings and len(self.warnings) < MAX_WARNINGS:
            self.warnings.append(message)


@dataclass(frozen=True)
class DirContext:
    """One directory of the walk: the names in it and read access to its files."""

    scan: Scan
    directory: Path
    rel: str
    files: frozenset[str]
    dirs: frozenset[str]

    def has(self, name: str) -> bool:
        return name in self.files

    def path_of(self, name: str) -> str:
        return join_path(self.rel, name)

    def read(self, name: str) -> str | None:
        return read_text(self.directory / name) if name in self.files else None

    def matching(self, suffix: str) -> list[str]:
        return sorted(name for name in self.files if name.endswith(suffix))

    def _ancestors(self) -> Iterator[tuple[Path, str]]:
        current = self.directory
        while True:
            yield current, current.relative_to(self.scan.root).as_posix()
            if current == self.scan.root or current.parent == current:
                return
            current = current.parent

    def scan_read(self, rel: str, name: str) -> str | None:
        """Text of ``name`` in the folder ``rel`` (relative to the repository root)."""
        base = self.scan.root if rel == "." else self.scan.root / rel
        return read_text(base / name)

    def find_up(self, name: str) -> tuple[str, str] | None:
        """``(path relative to the repository root, text)`` of the nearest ``name``, looking in this
        directory first and then in each parent up to the repository root."""
        for directory, rel in self._ancestors():
            text = read_text(directory / name)
            if text is not None:
                return join_path(rel, name), text
        return None

    def find_up_file(self, *names: str) -> str | None:
        """Path of the nearest of ``names`` that exists (not a link), nearest directory first."""
        for directory, rel in self._ancestors():
            for name in names:
                candidate = directory / name
                if candidate.is_file() and not candidate.is_symlink():
                    return join_path(rel, name)
        return None

    def tool_version(self, *tools: str) -> tuple[str, str] | None:
        """``(source path, version)`` of the first of ``tools`` in the nearest .tool-versions."""
        found = self.find_up(".tool-versions")
        if found is None:
            return None
        source, text = found
        wanted = {tool: index for index, tool in enumerate(tools)}
        best: tuple[int, str] | None = None
        for line in text.splitlines():
            parts = line.split("#", 1)[0].split()
            if len(parts) >= 2 and parts[0] in wanted:
                version = first_version(parts[1])
                if version and (best is None or wanted[parts[0]] < best[0]):
                    best = (wanted[parts[0]], version)
        return (source, best[1]) if best else None

    def pin_file(self, pins: Pins, tool: str, filename: str) -> None:
        """Pin ``tool`` from the nearest ``filename`` whose first line holds a version."""
        found = self.find_up(filename)
        if found is not None:
            source, text = found
            first_line = text.strip().splitlines()[0] if text.strip() else ""
            pins.add(tool, first_version(first_line), source)

    def pin_tool_versions(self, pins: Pins, tool: str, *names: str) -> None:
        found = self.tool_version(*names)
        if found is not None:
            pins.add(tool, found[1], found[0])
