"""Pydantic request/response schemas for the workflow control API.

Distinct from the domain ORM models in ``gtaf_factory.database.models`` and
from the domain artefact schemas: these describe the HTTP wire format only and never leak internal SQLAlchemy details (e.g. no
raw ORM objects returned directly from a route).
"""

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class WorkflowCreateRequest(BaseModel):
    """Body for ``POST /workflows`` — the initial human problem statement."""

    title: str = Field(..., min_length=1, max_length=255, description="Short workflow title.")
    description: str = Field(
        ..., min_length=1, max_length=50_000, description="The problem statement itself."
    )
    source: str = Field(
        default="human", max_length=255, description="Who/what originated this problem statement."
    )
    context: str | None = Field(
        default=None,
        max_length=20_000,
        description="Optional extra context (e.g. target application).",
    )

    @field_validator("title", "description")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        # min_length=1 lets "   " through, which would create a workflow with no problem statement.
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class WorkflowCreateResponse(BaseModel):
    """Response for ``POST /workflows``."""

    workflow_id: uuid.UUID
    status: str = Field(description="Fixed 'created' for a successful creation.")
    current_state: str


class ArtefactRef(BaseModel):
    """A lightweight reference to a persisted artefact — not its full content."""

    id: uuid.UUID
    artefact_id: uuid.UUID
    type: str
    version: int
    status: str


class CheckpointSummary(BaseModel):
    """A compact view of a workflow's latest checkpoint."""

    checkpoint_id: uuid.UUID
    state: str
    status: str
    iteration_count: int
    created_at: datetime


class IterationLimitInfo(BaseModel):
    """Where a workflow stands against the correction loop's engineering-run limit.

    ``iteration_count`` is the number of times the workflow was sent back for correction; the
    workflow may start another engineering run while ``iteration_count < allowed_iterations``
    (see docs/architecture.md, correction loop, "Counting semantics").
    """

    iteration_count: int
    max_engineering_iterations: int = Field(description="The policy's limit.")
    granted_iterations: int = Field(description="Extra runs humans granted this workflow.")
    allowed_iterations: int = Field(description="max_engineering_iterations + granted_iterations")
    limit_reached: bool


class EscalationInfo(BaseModel):
    """The workflow's latest escalation report (present once it has been escalated).

    ``route`` tells an escalation apart from a technical failure: a workflow in
    ``HUMAN_INTERVENTION_REQUIRED`` (or ``FAILED`` after ``on_exhaustion: failed``) carries
    ``escalated`` here; a ``FAILED`` workflow without this block failed technically.
    """

    route: str = Field(default="escalated")
    reason: str
    outcome: str
    report_artefact_id: uuid.UUID
    report_version: int
    report: dict[str, Any] = Field(description="The escalation_report artefact content.")


class CostRunInfo(BaseModel):
    """One run of one agent."""

    execution_id: uuid.UUID
    run_number: int = Field(description="The n-th run of this agent in the workflow.")
    label: str = Field(description='For example "initial run", "revision 1", "iteration 2".')
    model: str | None = None
    provider: str | None = None
    status: str
    started_at: datetime
    duration_seconds: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = Field(
        default=None,
        description="What the provider reported; null when none was (never estimated).",
    )
    retries: int = 0


class CostAgentInfo(BaseModel):
    agent: str
    display_name: str
    run_count: int
    total_cost_usd: float | None = None
    input_tokens: int
    output_tokens: int
    duration_seconds: float
    runs_without_cost: int
    runs: list[CostRunInfo] = Field(default_factory=list)


class CostSummaryInfo(BaseModel):
    """What the workflow has cost so far, per agent and per run (any state, cancelled included)."""

    workflow_id: uuid.UUID
    state: str = Field(description="The stage the figures run up to.")
    total_cost_usd: float | None = None
    input_tokens: int
    output_tokens: int
    duration_seconds: float
    run_count: int
    runs_without_cost: int
    complete: bool = Field(description="False when some run has no reported cost: a lower bound.")
    note: str | None = None
    agents: list[CostAgentInfo] = Field(default_factory=list)


class WorkflowResponse(BaseModel):
    """Response for ``GET /workflows/{workflow_id}``."""

    workflow_id: uuid.UUID
    name: str
    status: str
    current_state: str
    iteration_count: int
    created_at: datetime
    updated_at: datetime
    latest_checkpoint: CheckpointSummary | None = None
    artefacts: list[ArtefactRef] = Field(default_factory=list)
    iteration_limit: IterationLimitInfo | None = None
    escalation: EscalationInfo | None = None
    cost_summary: CostSummaryInfo | None = None


class ApprovalRequest(BaseModel):
    """Body for approve-product / reject-product.

    Deliberately has no identity field (e.g. ``approved_by``) — the
    actor is derived server-side from the ``X-Actor-Id`` header (see
    ``gtaf_factory.api.dependencies.get_human_actor_id``), never trusted from the
    request body.
    """

    comment: str | None = Field(
        default=None, max_length=10_000, description="Optional free-text comment."
    )


class RevisionRequest(BaseModel):
    """Body for ``request-product-revision``."""

    comment: str = Field(
        ...,
        min_length=1,
        max_length=10_000,
        description="Required: what should change. Fed back to the PM Agent's next run.",
    )

    @field_validator("comment")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class CancelRequest(BaseModel):
    """Body for ``cancel``."""

    comment: str | None = Field(
        default=None, max_length=10_000, description="Optional free-text comment."
    )


class ResolveInterventionRequest(BaseModel):
    """Body for ``resolve-intervention``.

    The decision is an explicit enum value, never parsed from free text. No identity field: the
    human is derived from the ``X-Actor-Id`` header.
    """

    decision: Literal["grant_additional_iterations", "cancel", "mark_failed"]
    additional_iterations: int | None = Field(
        default=None,
        description=(
            "Only for grant_additional_iterations: how many more engineering runs (1 up to "
            "review_loop.max_granted_iterations; defaults to 2 when omitted)."
        ),
    )
    comment: str | None = Field(
        default=None, max_length=10_000, description="Optional free-text comment."
    )


class ResolveInterventionResponse(BaseModel):
    """Response for ``POST /workflows/{workflow_id}/resolve-intervention``."""

    workflow_id: uuid.UUID
    current_state: str
    decision: str
    approval_id: uuid.UUID
    resolved_by: str
    resolved_at: datetime
    granted_iterations: int | None = None
    iteration_limit: IterationLimitInfo


class ApprovalResponse(BaseModel):
    """Response for approve-product / reject-product / request-product-revision / cancel."""

    workflow_id: uuid.UUID
    current_state: str
    decision: str
    approved_by: str
    # Set when the decision ends the workflow (reject, cancel): the cost up to that stage.
    cost_summary: CostSummaryInfo | None = None


class ResumeResponse(BaseModel):
    """Response for ``POST /workflows/{workflow_id}/resume``."""

    workflow_id: uuid.UUID
    current_state: str
    resumed_from_checkpoint_id: uuid.UUID
    artefact_count: int


class PMRunResponse(BaseModel):
    """Response for ``POST /workflows/{workflow_id}/run-pm``."""

    workflow_id: uuid.UUID
    current_state: str
    opportunity_artefact_id: uuid.UUID
    opportunity_version: int
    user_story_artefact_id: uuid.UUID
    user_story_version: int
    attempts: int
    security_notes: list[str] = Field(
        default_factory=list,
        description="Instructions in the request the PM did not follow, and risky parts it kept.",
    )


class DesignRunResponse(BaseModel):
    """Response for ``POST /workflows/{workflow_id}/run-design``.

    ``content``/``markdown`` carry the same validated Design payload and
    rendered Markdown the ``run_design`` node already computes internally
    (``gtaf_factory.orchestrator.design.service.DesignRunResult``) — previously
    dropped at the graph-result boundary, leaving callers with only IDs.
    ``current_state`` reflects the workflow's state after the readiness
    gate runs: ``READY_FOR_IMPLEMENTATION`` on full success.
    """

    workflow_id: uuid.UUID
    current_state: str
    design_artefact_id: uuid.UUID
    design_version: int
    attempts: int
    content: dict[str, Any]
    markdown: str


class ErrorResponse(BaseModel):
    """Uniform error body for every non-2xx response from this API."""

    detail: str


class ChangeSetItem(BaseModel):
    """One reason a change set waits for a person (``engineering.risky_changes``)."""

    kind: str
    path: str
    detail: str


class PendingChangeSetResponse(BaseModel):
    """Response for ``GET /workflows/{workflow_id}/change-set``."""

    workflow_id: uuid.UUID
    run_artefact_id: uuid.UUID
    iteration: int | None = None
    commit_sha: str | None = None
    branch: str | None = None
    items: list[ChangeSetItem]


class ChangeSetDecisionRequest(BaseModel):
    """Body for ``approve-change-set`` / ``reject-change-set``. No identity field: the human is
    derived from the ``X-Actor-Id`` header. A rejection needs a comment (the next run's
    feedback)."""

    comment: str | None = Field(default=None, max_length=10_000)


class ChangeSetDecisionResponse(BaseModel):
    """Response for the change-set decision endpoints."""

    workflow_id: uuid.UUID
    current_state: str
    decision: str
    approval_id: uuid.UUID
    decided_by: str
    decided_at: datetime


class CostGrantRequest(BaseModel):
    """Body for ``grant-budget``: dollars to add on top of the workflow's cost cap."""

    amount_usd: float = Field(..., gt=0, le=100)
    comment: str | None = Field(default=None, max_length=2_000)


class CostGrantResponse(BaseModel):
    """Response for ``POST /workflows/{workflow_id}/grant-budget``."""

    workflow_id: uuid.UUID
    approval_id: uuid.UUID
    granted_by: str
    amount_usd: float
    spent_usd: float
    cap_usd: float | None
