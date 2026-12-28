"""Response schemas for the read-only traceability endpoints.

Every field is an identifier, a version, a type, who produced the artefact (agent, model and
provider, prompt version), a timestamp or a status, plus the few small facts a node carries (a
commit SHA, an MR IID, a decision). There is no field for content, logs, diffs or prompts, so
none can be returned.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class TraceNodeResponse(BaseModel):
    artefact_id: uuid.UUID = Field(description="The artefact's lineage id (what parent_ids hold).")
    version: int
    row_id: uuid.UUID
    workflow_id: uuid.UUID
    type: str
    display_id: str | None = Field(
        default=None, description="Human-readable id: US-001, DS-001, a run id, !12 for an MR."
    )
    iteration: int | None = None
    status: str
    produced_by: str
    model_provider: str | None = None
    prompt_version: str | None = None
    created_at: datetime
    parent_ids: list[str]
    facts: dict[str, Any] = Field(default_factory=dict)


class TraceHitResponse(BaseModel):
    depth: int = Field(description="Edges from the starting artefact (0 is the artefact itself).")
    node: TraceNodeResponse


class EdgeEndResponse(BaseModel):
    artefact_id: uuid.UUID
    version: int


class EdgeResponse(BaseModel):
    child: EdgeEndResponse
    parent_artefact_id: str
    parent: EdgeEndResponse | None = Field(
        default=None, description="None for a parent that does not exist (a dangling link)."
    )
    resolution: str = Field(description="pinned | timeline | latest | missing | malformed")


class ArtefactTraceResponse(BaseModel):
    """``GET /artefacts/{artefact_id}/trace``."""

    direction: str
    start: TraceNodeResponse
    nodes: list[TraceHitResponse]
    edges: list[EdgeResponse]
    missing: list[EdgeResponse] = Field(default_factory=list)
    cycles: list[list[EdgeEndResponse]] = Field(default_factory=list)
    roots: list[TraceNodeResponse] = Field(
        default_factory=list, description="Upstream: the research the artefact came from."
    )
    truncated: bool = False


class IterationResponse(BaseModel):
    iteration: int
    commit_sha: str | None = None
    engineering_runs: list[TraceNodeResponse]
    tasks: list[TraceNodeResponse]
    ci_results: list[TraceNodeResponse]
    reviews: list[TraceNodeResponse]
    execution_results: list[TraceNodeResponse] = Field(
        description="The run's and the CI step's execution-result artefacts: metadata only."
    )
    escalations: list[TraceNodeResponse]


class LinkageProblemResponse(BaseModel):
    code: str
    artefact_id: uuid.UUID
    version: int
    type: str
    parent_id: str | None = None
    message: str


class IntegrityResponse(BaseModel):
    ok: bool = Field(description="True when no artefact has a missing or dangling parent.")
    problems: list[LinkageProblemResponse]


class FullChainResponse(BaseModel):
    """``GET /workflows/{workflow_id}/trace``."""

    workflow_id: uuid.UUID
    commit_sha: str | None = None
    research: list[TraceNodeResponse]
    opportunities: list[TraceNodeResponse]
    epics: list[TraceNodeResponse]
    stories: list[TraceNodeResponse]
    designs: list[TraceNodeResponse]
    iterations: list[IterationResponse]
    merge_request: TraceNodeResponse | None = None
    other: list[TraceNodeResponse] = Field(default_factory=list)
    ordered: list[TraceNodeResponse] = Field(
        description="Every artefact of the chain in order: research to merge request."
    )
    integrity: IntegrityResponse


class LookupMatchResponse(BaseModel):
    workflow_id: uuid.UUID
    artefact: TraceNodeResponse
    trace_path: str = Field(description="Where to read this workflow's full chain.")


class LookupResponse(BaseModel):
    """``GET /trace/lookup``."""

    query: dict[str, str]
    matches: list[LookupMatchResponse]
