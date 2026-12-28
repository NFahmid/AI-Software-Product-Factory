"""When a design must be shown to a person before engineering starts (WS2).

The design gate is optional (a front-end turns it on). A story that changes or replaces existing
behaviour, or names things the repository profile does not know, now holds at the design gate even
when it is off: in the audit of six Flutter merge requests, the story that replaced the app's
cross-chapter navigation went straight to engineering, and no one saw the change until the MR.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService


def design_approval_reasons(story: Mapping[str, Any]) -> list[str]:
    """Why this story's design needs a person's approval (empty: it does not)."""
    reasons: list[str] = []
    changes = story.get("behaviour_changes") or []
    if changes:
        reasons.append(f"the story changes {len(changes)} existing behaviour(s)")
    conflicts = [
        o
        for o in story.get("overlaps") or []
        if isinstance(o, Mapping) and o.get("relation") in {"replaces", "conflicts"}
    ]
    if conflicts:
        reasons.append(
            "it replaces or conflicts with " + ", ".join(str(o.get("fact_id")) for o in conflicts)
        )
    report = story.get("grounding") or {}
    if isinstance(report, Mapping) and report.get("unverified_names"):
        reasons.append(
            "it names things the repository profile does not know: "
            + ", ".join(str(n) for n in list(report["unverified_names"])[:5])
        )
    return reasons


def workflow_design_approval_reasons(db: Session, workflow_id: uuid.UUID) -> list[str]:
    """``design_approval_reasons`` of the workflow's latest user story (empty without one)."""
    stories = [
        a
        for a in ArtefactService(db).get_for_workflow(workflow_id)
        if a.type is ArtefactType.USER_STORY
    ]
    if not stories:
        return []
    latest = max(stories, key=lambda a: (a.created_at, a.version))
    return design_approval_reasons(latest.content)
