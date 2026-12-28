"""The reference files for a workflow's story, from its pinned profile.

``gtaf_factory.agents.common.ui_references`` picks the existing files closest to a story; this module feeds it
the pinned profile's style facts, the story and (once there is one) the design, and reads the
chosen files: from the profile's stored UI sources (the pinned commit; Design and Reviewer) or from
a checkout (the Engineer's workspace, which holds the branch as it is now).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.common.ui_references import (
    ReferenceChoice,
    profile_reader,
    render_references,
    select_references,
    story_text,
)
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.schemas.repo_profile import RepoProfileContent

MAX_READ_BYTES = 200_000


@dataclass(frozen=True)
class References:
    choices: list[ReferenceChoice] = field(default_factory=list)
    #: The chosen files verbatim, labelled, fitted to the budget ("" when none).
    text: str = ""

    def paths(self) -> list[str]:
        return [c.path for c in self.choices]


def pinned_style(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The pinned profile's full style facts (including the stored UI sources), or None."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.repo_profile_id is None:
        return None
    row = db.get(RepoProfile, workflow.repo_profile_id)
    if row is None:
        return None
    style = RepoProfileContent.model_validate(row.content).facts.style
    return style.model_dump() if style.ui_index else None


def workspace_reader(root: Path) -> Callable[[str], str | None]:
    """Read a file of the checkout at ``root`` (inside it only, bounded)."""
    base = root.resolve()

    def read(relative: str) -> str | None:
        try:
            path = (base / relative).resolve()
            path.relative_to(base)
            if not path.is_file() or path.stat().st_size > MAX_READ_BYTES:
                return None
            return path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        except (OSError, ValueError):
            return None

    return read


def design_choices(design: Mapping[str, Any] | None) -> tuple[list[str], list[str]]:
    """``(reference files, component paths built with)`` from a design's ``ui_consistency``."""
    section = (design or {}).get("ui_consistency")
    if not isinstance(section, Mapping):
        return [], []
    chosen = [
        str(r.get("path"))
        for r in section.get("reference_files") or []
        if isinstance(r, Mapping) and r.get("path")
    ]
    build_with = [
        str(s.get("build_with"))
        for s in section.get("element_specs") or []
        if isinstance(s, Mapping)
        and isinstance(s.get("build_with"), str)
        and "/" in str(s.get("build_with"))
        and not str(s.get("build_with")).startswith("recipe:")
    ]
    return chosen, build_with


def references_for(
    db: Session,
    workflow_id: uuid.UUID,
    story: Mapping[str, Any] | None,
    design: Mapping[str, Any] | None,
    max_chars: int,
    *,
    read: Callable[[str], str | None] | None = None,
) -> References:
    """The files to build ``story`` like, read with ``read`` (default: the pinned profile)."""
    if max_chars <= 0:
        return References()
    style = pinned_style(db, workflow_id)
    if style is None:
        return References()
    chosen, build_with = design_choices(design)
    choices = select_references(
        style, story_text(story, design), chosen=chosen, build_with=build_with
    )
    stored = profile_reader(style)

    def reader(path: str) -> str | None:
        text = read(path) if read is not None else None
        return text if text is not None else stored(path)

    return References(choices=choices, text=render_references(choices, reader, max_chars))


__all__ = ["References", "design_choices", "pinned_style", "references_for", "workspace_reader"]
