"""Which folders a parent build already covers.

A multi-module repository (Maven ``<modules>``, Gradle ``include``, npm/pnpm ``workspaces``, a
Cargo workspace, a ``go.work``) is built and tested from its root: the root command, ``mvn test``
for example, runs every module. Asking how to test each module on its own is a wrong question, and
the Environment Agent, with no module-level command to justify, answers "none". These helpers say
whether a folder is a member of a parent that already has a test command, so it is not asked about.

Everything is read as text with small, bounded patterns: nothing of the repository is executed.
"""

from __future__ import annotations

import fnmatch
import json
import re
import tomllib
from pathlib import Path

from gtaf_factory.agents.repo_profile.code_map import _join_dir, _read

_XML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_MAVEN_MODULE = re.compile(r"<module>\s*([^<\s][^<]*?)\s*</module>")
_GRADLE_INCLUDE = re.compile(r"\binclude\s*\(?([^\n)]*)")
_QUOTED = re.compile(r"""["']([^"']+)["']""")
_GO_USE = re.compile(r"^\s*(?:use\s+)?(\./[^\s)]+|\.[^\s)]*)\s*$", re.MULTILINE)
MAX_MEMBERS = 200


def _maven(text: str) -> list[str]:
    return _MAVEN_MODULE.findall(_XML_COMMENT.sub("", text))[:MAX_MEMBERS]


def _gradle(text: str) -> list[str]:
    members: list[str] = []
    for line in _GRADLE_INCLUDE.findall(text):
        for name in _QUOTED.findall(line):
            members.append(name.strip(":").replace(":", "/"))
    return members[:MAX_MEMBERS]


def _npm(text: str) -> list[str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    workspaces = data.get("workspaces") if isinstance(data, dict) else None
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    return [w for w in workspaces if isinstance(w, str)][:MAX_MEMBERS] if workspaces else []


def _pnpm(text: str) -> list[str]:
    globs: list[str] = []
    in_packages = False
    for line in text.splitlines():
        if re.match(r"^packages\s*:", line):
            in_packages = True
            continue
        if in_packages:
            item = re.match(r"^\s*-\s*['\"]?([^'\"#\s]+)", line)
            if item:
                globs.append(item.group(1))
            elif line.strip() and not line.startswith((" ", "\t")):
                break
    return globs[:MAX_MEMBERS]


def _cargo(text: str) -> list[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    members = (data.get("workspace") or {}).get("members") or []
    return [m for m in members if isinstance(m, str)][:MAX_MEMBERS]


def _go_work(text: str) -> list[str]:
    return [m for m in _GO_USE.findall(text)][:MAX_MEMBERS]


#: Manifest name -> how its members are read. Each yields paths or globs relative to its folder.
_READERS = {
    "pom.xml": _maven,
    "settings.gradle": _gradle,
    "settings.gradle.kts": _gradle,
    "package.json": _npm,
    "pnpm-workspace.yaml": _pnpm,
    "Cargo.toml": _cargo,
    "go.work": _go_work,
}


def members_of(root: Path, folder: str) -> list[str]:
    """Folders (relative to the repository root) that the build in ``folder`` declares as its
    members. Globs (``packages/*``) stay globs."""
    found: list[str] = []
    for name, reader in _READERS.items():
        path = name if folder == "." else f"{folder}/{name}"
        text = _read(root, path)
        if not text:
            continue
        for member in reader(text):
            joined = _join_dir(folder, member)
            if joined is not None:
                found.append(joined)
    return found


def _matches(member: str, candidate: str) -> bool:
    if member == candidate:
        return True
    if any(ch in member for ch in "*?["):
        return fnmatch.fnmatchcase(candidate, member)
    return candidate.startswith(member + "/")


def covered_by_parent(root: Path, folder: str, tested: set[str]) -> str | None:
    """The tested ancestor folder whose build lists ``folder`` as a member, or None."""
    if folder == ".":
        return None
    parts = folder.split("/")
    ancestors = ["."] + ["/".join(parts[:i]) for i in range(1, len(parts))]
    for ancestor in ancestors:
        if ancestor not in tested:
            continue
        if any(_matches(member, folder) for member in members_of(root, ancestor)):
            return ancestor
    return None


__all__ = ["covered_by_parent", "members_of"]
