"""Turning the Environment Agent's answer into check commands, under the factory's own rules.

The model reads the repository's text, so its answer is untrusted: every command must pass the
same rules as a command read from the repository's files (a known tool at the start, no shell
syntax, not a server or a migration), start with an executable the sandbox policy lets a check
run, and run in a folder that exists and has the project the command belongs to. A command that
breaks a rule is dropped and the reason goes back to the model.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.agents.repo_profile.code_map import (
    _accept,
    _covers,
    _folders,
    _join_dir,
    _kind,
    _resolve_directory,
)
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.schemas.repo_profile import CommandHint

SOURCE = "environment-agent"
_KINDS = frozenset({"test", "lint", "typecheck", "build", "format"})
MAX_CHECKS = 12


class EnvironmentParseError(ValueError):
    """The answer is not the JSON object the prompt asks for."""


@dataclass
class ParsedChecks:
    hints: list[CommandHint] = field(default_factory=list)
    #: Why each refused command was refused (sent back to the model).
    refused: list[str] = field(default_factory=list)


def parse_checks(
    text: str,
    root: Path,
    *,
    needing: Collection[str],
    existing: Collection[CommandHint],
    allowed: Callable[[str], bool],
) -> ParsedChecks:
    """The checks of the answer that pass every rule. ``allowed(command)``: may a check run it?"""
    try:
        data, _ = parse_model_json(text)
    except Exception as exc:  # noqa: BLE001 - any parse failure is the same refusal
        raise EnvironmentParseError(f"not a JSON object: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("components"), list):
        raise EnvironmentParseError('the answer must be {"components": [...]}')
    folders = _folders(root)
    out = ParsedChecks()
    kept = list(existing)
    for component in data["components"]:
        if not isinstance(component, dict):
            continue
        directory = _join_dir(".", str(component.get("directory") or "."))
        checks = component.get("checks") or []
        if directory is None or directory not in needing:
            if checks:
                out.refused.append(
                    f"{component.get('directory')!r} is not one of folders_needing_checks"
                )
            continue
        for check in checks if isinstance(checks, list) else []:
            if not isinstance(check, dict):
                continue
            command = " ".join(str(check.get("command") or "").split())
            kind = str(check.get("kind") or "")
            why = _refusal(root, command, kind, directory, folders, allowed)
            if why is not None:
                out.refused.append(f"{directory}: `{command}`: {why}")
                continue
            if any(h.directory == directory and _covers(h.command, command) for h in kept):
                continue
            hint = CommandHint(
                kind=kind,  # type: ignore[arg-type]
                command=command,
                source=SOURCE,
                directory=directory,
                advisory=bool(check.get("advisory")),
            )
            kept.append(hint)
            out.hints.append(hint)
            if len(out.hints) >= MAX_CHECKS:
                return out
    return out


def _refusal(
    root: Path,
    command: str,
    kind: str,
    directory: str,
    folders: list[str],
    allowed: Callable[[str], bool],
) -> str | None:
    if kind not in _KINDS:
        return f"kind {kind!r} is not one of {sorted(_KINDS)}"
    if not _accept(command):
        return "not one simple command starting with a known tool (no shell syntax, no installs)"
    if _kind(command) == "run":
        return "a server, watcher or database command never finishes or needs services"
    if not allowed(command):
        return "its executable is not one a check may run in the sandbox"
    if _resolve_directory(root, command, directory, folders) != directory:
        return "the folder does not have the project this command belongs to"
    return None


__all__ = ["SOURCE", "EnvironmentParseError", "ParsedChecks", "parse_checks"]
