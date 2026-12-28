"""What the Environment Agent reads: the folders without checks and the repository's own files.

Deterministic and bounded. Every text goes through ``redact_secrets``; denied names (``.env``,
keys) are never read; manifests are shortened to what says how a project is built and tested
(a package.json's scripts and dependency names, not its whole text).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from gtaf_factory.agents.engineer.context.repo_loader import is_denied_name
from gtaf_factory.agents.environment.aggregates import covered_by_parent
from gtaf_factory.agents.repo_profile.code_map import _folders, _read
from gtaf_factory.factory_common.redaction import redact_secrets
from gtaf_factory.schemas.repo_profile import ProfileFacts

MAX_FOLDERS = 8
MAX_MANIFEST_CHARS = 2_500
MAX_CI_CHARS = 4_000
MAX_INSTRUCTION_CHARS = 5_000
MAX_LAYOUT_ENTRIES = 120
#: Folders that hold no project of their own even when they have a manifest.
_NOT_A_PROJECT = ("docs", "doc", "examples", "example", "fixtures", "samples", "scripts")


def folders_without_checks(facts: ProfileFacts, root: Path | None = None) -> list[str]:
    """Folders with a project manifest and no test check among the commands already found.

    A folder that a tested parent build lists as a member (a Maven module, a Gradle subproject, an
    npm workspace, a Cargo workspace member) is covered by the parent's command and is left out.
    That needs the checkout (``root``); without it every manifest folder is considered."""
    tested = {h.directory for h in facts.validation_commands if h.kind == "test"}
    folders: list[str] = []
    for path in facts.manifests:
        folder = path.rsplit("/", 1)[0] if "/" in path else "."
        first = folder.split("/", 1)[0]
        if folder in tested or folder in folders or first in _NOT_A_PROJECT:
            continue
        if root is not None and covered_by_parent(root, folder, tested) is not None:
            continue
        folders.append(folder)
    return folders[:MAX_FOLDERS]


#: Build tool executables by the manifest that shows a repository uses them. A tool of this kind
#: may be missing from the sandbox today (its stack is set up later), and is still the right
#: command for the repository.
ECOSYSTEM_TOOLS: dict[str, tuple[str, ...]] = {
    "pom.xml": ("mvn",),
    "build.gradle": ("gradle",),
    "build.gradle.kts": ("gradle",),
    "go.mod": ("go",),
    "Cargo.toml": ("cargo",),
    "Gemfile": ("bundle", "rake"),
    "composer.json": ("composer", "phpunit"),
    "mix.exs": ("mix",),
}


def tools_after_setup(facts: ProfileFacts, available: list[str]) -> list[str]:
    """Build tools the repository's manifests call for that the sandbox cannot run yet."""
    have = set(available)
    wanted: list[str] = []
    for path in facts.manifests:
        for tool in ECOSYSTEM_TOOLS.get(path.rsplit("/", 1)[-1], ()):
            if tool not in have and tool not in wanted:
                wanted.append(tool)
    return wanted


def _short(text: str | None, limit: int) -> str:
    if not text:
        return ""
    clean = redact_secrets(text)
    return clean if len(clean) <= limit else clean[:limit] + "\n... (shortened)"


def _package_json(text: str) -> dict[str, Any] | str:
    """A package.json as the part that says how it is built and tested (an object, so the model
    reads it as JSON rather than as an escaped string)."""
    try:
        data = json.loads(redact_secrets(text))
    except json.JSONDecodeError:
        return _short(text, MAX_MANIFEST_CHARS)
    if not isinstance(data, dict):
        return ""
    summary: dict[str, Any] = {
        "scripts": data.get("scripts") or {},
        "dependencies": sorted((data.get("dependencies") or {}).keys())[:60],
        "devDependencies": sorted((data.get("devDependencies") or {}).keys())[:60],
    }
    for key in ("packageManager", "engines", "jest", "type"):
        if key in data:
            summary[key] = data[key]
    return summary


def build_material(root: Path, facts: ProfileFacts, needing: list[str]) -> dict[str, Any]:
    """The JSON object the Environment Agent is shown (all of it data about the repository)."""
    manifests: dict[str, Any] = {}
    for path in facts.manifests:
        name = path.rsplit("/", 1)[-1]
        if is_denied_name(name):
            continue
        text = _read(root, path)
        if text is None:
            continue
        manifests[path] = (
            _package_json(text) if name == "package.json" else _short(text, MAX_MANIFEST_CHARS)
        )
    ci = {name: _short(_read(root, name), MAX_CI_CHARS) for name in facts.ci_config[:4]}
    instructions = {
        name: _short(_read(root, name), MAX_INSTRUCTION_CHARS)
        for name in facts.instruction_files[:3]
    }
    return {
        "folders_needing_checks": needing,
        "already_found": [
            {"directory": h.directory, "kind": h.kind, "command": h.command}
            for h in facts.validation_commands
        ],
        "manifests": manifests,
        "ci": {k: v for k, v in ci.items() if v},
        "instructions": {k: v for k, v in instructions.items() if v},
        "layout": [f for f in _folders(root) if f != "."][:MAX_LAYOUT_ENTRIES],
    }


__all__ = ["ECOSYSTEM_TOOLS", "build_material", "folders_without_checks", "tools_after_setup"]
