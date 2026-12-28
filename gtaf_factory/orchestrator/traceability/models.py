"""The plain data the traceability service works on.

A ``TraceNode`` is one *version* of one artefact reduced to what tracing needs: its identity, who
produced it, when, its parent lineage ids, the version pins that say which version of a parent
lineage it was built on, and a few small, safe facts (a commit SHA, an MR IID, a decision). Logs,
diffs, prompts and free-form content are never copied into a node, so nothing a node holds can be
a secret or a raw log.

Everything here is pure: building a node from stored fields needs no database.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from gtaf_factory.database.models.artefact import ArtefactType

NodeKey = tuple[uuid.UUID, int]  # (lineage id, version)

_MAX_TEXT = 200


class Resolution(enum.StrEnum):
    """How a parent lineage id was turned into one version."""

    PINNED = "pinned"  # the child's content says which version it was built on
    TIMELINE = "timeline"  # the newest version that existed when the child was written
    LATEST = "latest"  # fallback: the newest version (nothing older than the child exists)
    MISSING = "missing"  # the lineage does not exist (a dangling parent)
    MALFORMED = "malformed"  # the parent id is not a UUID


@dataclass(frozen=True)
class TraceNode:
    row_id: uuid.UUID
    artefact_id: uuid.UUID
    workflow_id: uuid.UUID
    type: ArtefactType
    version: int
    status: str
    produced_by: str
    model_provider: str | None
    prompt_version: str | None
    created_at: datetime
    parent_ids: tuple[str, ...] = ()
    pins: Mapping[str, int] = field(default_factory=dict)
    display_id: str | None = None
    iteration: int | None = None
    facts: Mapping[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> NodeKey:
        return (self.artefact_id, self.version)

    def to_dict(self) -> dict[str, Any]:
        return {
            "artefact_id": str(self.artefact_id),
            "version": self.version,
            "row_id": str(self.row_id),
            "workflow_id": str(self.workflow_id),
            "type": self.type.value,
            "display_id": self.display_id,
            "iteration": self.iteration,
            "status": self.status,
            "produced_by": self.produced_by,
            "model_provider": self.model_provider,
            "prompt_version": self.prompt_version,
            "created_at": self.created_at.isoformat(),
            "parent_ids": list(self.parent_ids),
            "facts": dict(self.facts),
        }


@dataclass(frozen=True)
class Edge:
    """``child`` was built from ``parent_artefact_id`` (resolved to ``parent`` when it exists)."""

    child: NodeKey
    parent_artefact_id: str
    parent: NodeKey | None
    resolution: Resolution
    #: A pin named a version of the parent that is not stored (the edge fell back to another).
    pin_version_missing: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "child": {"artefact_id": str(self.child[0]), "version": self.child[1]},
            "parent_artefact_id": self.parent_artefact_id,
            "parent": (
                {"artefact_id": str(self.parent[0]), "version": self.parent[1]}
                if self.parent is not None
                else None
            ),
            "resolution": self.resolution.value,
        }


def _text(value: Any, limit: int = _MAX_TEXT) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def extract_pins(content: Mapping[str, Any] | None) -> dict[str, int]:
    """``{lineage id: version}`` the artefact says it was built on.

    Three places say it: an explicit ``parent_versions`` map (engineering tasks and runs, whose
    ``parent_ids`` name review and CI result lineages that gain a version per iteration), the same
    map under ``traceability`` (engineering runs), and every ``source_<x>_id`` /
    ``source_<x>_version`` pair at the top level (designs, CI results, reviews, merge requests).
    """
    pins: dict[str, int] = {}
    if not isinstance(content, Mapping):
        return pins
    for holder in (content, content.get("traceability")):
        explicit = holder.get("parent_versions") if isinstance(holder, Mapping) else None
        if isinstance(explicit, Mapping):
            for lineage, version in explicit.items():
                if _int(version) is not None:
                    pins[str(lineage)] = int(version)
    for key, value in content.items():
        if key.endswith("_id") and isinstance(value, str):
            version = _int(content.get(key[: -len("_id")] + "_version"))
            if version is not None:
                pins.setdefault(value, version)
    return pins


def extract_facts(
    artefact_type: ArtefactType, content: Mapping[str, Any] | None
) -> tuple[str | None, int | None, dict[str, Any]]:
    """``(display id, iteration, facts)``: the human-readable id and the few safe facts to show."""
    c: Mapping[str, Any] = content if isinstance(content, Mapping) else {}
    facts: dict[str, Any] = {}
    display: str | None = None
    iteration = _int(c.get("iteration"))
    t = ArtefactType
    if artefact_type is t.RESEARCH:
        display = _text(c.get("research_id"), 60)
    elif artefact_type is t.PRODUCT_OPPORTUNITY:
        display = _text(c.get("opportunity_id"), 60)
    elif artefact_type is t.USER_STORY:
        display = _text(c.get("story_id"), 60)
        facts["title"] = _text(c.get("title"))
    elif artefact_type is t.DESIGN:
        display = _text(c.get("design_id"), 60)
    elif artefact_type is t.ENGINEERING_TASK:
        manifest = c.get("manifest")
        iteration = _int(manifest.get("iteration")) if isinstance(manifest, Mapping) else None
    elif artefact_type is t.ENGINEERING_RUN:
        display = _text(c.get("run_id"), 60)
        facts.update(
            run_status=_text(c.get("status"), 40),
            commit_sha=_text(c.get("commit_sha"), 64),
            branch=_text(c.get("branch")),
            pushed=c.get("pushed") if isinstance(c.get("pushed"), bool) else None,
            story_id=_text(c.get("story_id"), 60),
        )
    elif artefact_type is t.CODE_EXECUTION_RESULT:
        display = _text(c.get("run_id"), 60)
    elif artefact_type is t.CI_RESULT:
        display = _text(c.get("run_id"), 60)
        facts["ci_status"] = _text(c.get("status"), 40)
    elif artefact_type is t.REVIEW_REPORT:
        display = _text(c.get("review_id"), 60)
        facts["decision"] = _text(c.get("decision"), 40)
    elif artefact_type is t.MERGE_REQUEST:
        iid = _int(c.get("mr_iid"))
        display = f"!{iid}" if iid is not None else None
        facts.update(
            mr_iid=iid,
            mr_url=_text(c.get("mr_url"), 500),
            draft=c.get("draft") if isinstance(c.get("draft"), bool) else None,
            commit_sha=_text(c.get("commit_sha"), 64),
            source_branch=_text(c.get("source_branch")),
            target_branch=_text(c.get("target_branch")),
            repository=_text(c.get("repository"), 300),
        )
        iteration = _int(c.get("iteration"))
    elif artefact_type is t.ESCALATION_REPORT:
        facts.update(reason=_text(c.get("reason"), 60), outcome=_text(c.get("outcome"), 60))
        iteration = _int(c.get("current_iteration"))
    return display, iteration, {k: v for k, v in facts.items() if v is not None}


def make_node(
    *,
    row_id: uuid.UUID,
    artefact_id: uuid.UUID,
    workflow_id: uuid.UUID,
    type: ArtefactType,
    version: int,
    status: str,
    produced_by: str,
    model_provider: str | None,
    prompt_version: str | None,
    created_at: datetime,
    parent_ids: list[str] | None,
    content: Mapping[str, Any] | None,
) -> TraceNode:
    display, iteration, facts = extract_facts(type, content)
    return TraceNode(
        row_id=row_id,
        artefact_id=artefact_id,
        workflow_id=workflow_id,
        type=type,
        version=version,
        status=str(status),
        produced_by=produced_by,
        model_provider=model_provider,
        prompt_version=prompt_version,
        created_at=created_at,
        parent_ids=tuple(str(p) for p in (parent_ids or [])),
        pins=extract_pins(content),
        display_id=display,
        iteration=iteration,
        facts=facts,
    )
