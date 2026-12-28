"""Engineering checklists by kind of change (``policies/checklists``, WS3).

A story's ``tags`` (persistence, scope, navigation, ...) select the checklist items; the Engineer
gets them as rules and the Reviewer as questions. ``core.yaml`` is stack-neutral; a toolchain file
(``dart-flutter.yaml``) adds items for that stack. Pure data: no code is named from YAML.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import yaml

CHECKLIST_DIR = Path(__file__).resolve().parents[1] / "policies" / "checklists"


class ChecklistError(ValueError):
    """A checklist file is malformed (checked when loaded, never defaulted)."""


def _load(path: Path) -> dict[str, list[str]]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ChecklistError(f"{path.name}: version must be 1")
    lists = data.get("checklists") or {}
    if not isinstance(lists, dict):
        raise ChecklistError(f"{path.name}: checklists must be a mapping")
    out: dict[str, list[str]] = {}
    for tag, items in lists.items():
        if not isinstance(items, list) or not all(isinstance(i, str) and i for i in items):
            raise ChecklistError(f"{path.name}: {tag} must be a list of non-empty strings")
        out[str(tag)] = list(items)
    return out


def checklist_for(
    tags: Iterable[str], toolchain: str | None = None, directory: Path = CHECKLIST_DIR
) -> dict[str, list[str]]:
    """The items for ``tags``, core first then the toolchain's additions, by tag."""
    wanted = list(dict.fromkeys(str(t) for t in tags))
    if not wanted or not (directory / "core.yaml").exists():
        return {}
    core = _load(directory / "core.yaml")
    extra = (
        _load(directory / f"{toolchain}.yaml")
        if toolchain and (directory / f"{toolchain}.yaml").exists()
        else {}
    )
    out: dict[str, list[str]] = {}
    for tag in wanted:
        items = [*core.get(tag, []), *extra.get(tag, [])]
        if items:
            out[tag] = items
    return out


def render_checklist(lists: dict[str, list[str]], *, for_reviewer: bool = False) -> str:
    if not lists:
        return ""
    head = (
        "Checklist for this kind of change (check each one in the change; a broken item is a "
        "blocking issue when it can really happen):"
        if for_reviewer
        else "Checklist for this kind of change (follow each item; the Reviewer checks them):"
    )
    lines = [head]
    for tag, items in lists.items():
        lines.extend(f"- [{tag}] {item}" for item in items)
    return "\n".join(lines)
