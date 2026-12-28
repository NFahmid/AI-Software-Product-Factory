"""Turning a stored profile into the slice a given agent is shown."""

from __future__ import annotations

import uuid
from typing import Any, cast

from sqlalchemy.orm import Session

from gtaf_factory.agents.common.project_context import ProjectContext
from gtaf_factory.agents.pm.input import RepoFeature, RepoProfileContext
from gtaf_factory.agents.repo_profile.grounding import render_grounding
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.repo_profile.service import RepoProfileRef
from gtaf_factory.schemas.repo_profile import GroundingFacts, ProfileAgent, RepoProfileContent


def pm_context(ref: RepoProfileRef) -> RepoProfileContext:
    """The PM Agent's slice: the feature inventory, the constraints and a stack summary.

    Built only from ``RepoProfileContent.slice_for("pm")``, so what the PM may see is decided in
    one place (the schema), not here.
    """
    sliced = ref.content.slice_for("pm")
    features = cast(list[dict[str, Any]], sliced["features"])
    return RepoProfileContext(
        project_path=str(sliced["project_path"]),
        branch=str(sliced["branch"]),
        commit_sha=str(sliced["commit_sha"]),
        languages=tuple(cast(list[str], sliced["languages"])),
        summary=str(sliced["summary"]),
        features=tuple(
            RepoFeature(
                name=str(f["name"]),
                description=str(f["description"]),
                verified=not f["unverified"],
            )
            for f in features
        ),
        constraints=tuple(cast(list[str], sliced["constraints"])),
        non_goals=tuple(cast(list[str], sliced.get("non_goals", []))),
        domain_model=tuple(
            _entity_line(e) for e in cast(list[dict[str, Any]], sliced.get("domain_model", []))
        ),
        interfaces=tuple(
            _interface_line(i) for i in cast(list[dict[str, Any]], sliced.get("interfaces", []))
        ),
        reference={k: str(v) for k, v in ref.run_metadata().items()},
        grounding=(
            render_grounding(cast(dict[str, Any], sliced["grounding"]), samples=False)
            if sliced.get("grounding")
            else ""
        ),
    )


def pinned_grounding(
    db: Session, workflow_id: uuid.UUID
) -> tuple[GroundingFacts | None, str | None]:
    """The pinned profile's v5 grounding facts and its id; ``(None, None)`` when there are none."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.repo_profile_id is None:
        return None, None
    row = db.get(RepoProfile, workflow.repo_profile_id)
    if row is None:
        return None, None
    try:
        grounding = RepoProfileContent.model_validate(row.content).facts.grounding
    except ValueError:
        return None, None
    return (grounding if grounding.fact_ids() else None), str(row.profile_id)


def _entity_line(entity: dict[str, Any]) -> str:
    ident = f" ({entity['identifier']})" if entity.get("identifier") else ""
    fields = ", ".join(str(f) for f in entity.get("fields") or [])
    flag = " [unverified]" if entity.get("unverified") else ""
    return f"{entity.get('name')}{ident}: {fields or '(fields not listed)'}{flag}"


def _interface_line(interface: dict[str, Any]) -> str:
    flag = " [unverified]" if interface.get("unverified") else ""
    return f"[{interface.get('kind')}] {interface.get('name')}: {interface.get('behaviour')}{flag}"


def pinned_context(
    db: Session, workflow_id: uuid.UUID, agent: ProfileAgent
) -> ProjectContext | None:
    """``agent``'s slice of the profile pinned to ``workflow_id``; None when none is pinned.

    Database only (no GitLab, no model): Design, Engineer and Reviewer read the snapshot the PM
    stage pinned, so all of them see the same facts at the same commit.
    """
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.repo_profile_id is None:
        return None
    row = db.get(RepoProfile, workflow.repo_profile_id)
    if row is None:
        return None
    content = RepoProfileContent.model_validate(row.content)
    return ProjectContext(
        agent=agent,
        profile_id=str(row.profile_id),
        project_path=row.project_path,
        commit_sha=row.commit_sha,
        data=dict(content.slice_for(agent)),
    )
