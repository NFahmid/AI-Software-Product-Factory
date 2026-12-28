"""Escalation report artefact schema (artefact type ``ESCALATION_REPORT``).

Written, deterministically and without a model call, when the correction loop hands a workflow to
a human: because the iteration limit was reached, or because the Reviewer's decision was
``failed`` (FR-11, FR-12, NFR-09). It gives a human what they need to decide and to inspect
everything: why it escalated, one entry per engineering iteration (the run, its commit, its CI
result and outcome, its review and decision, the blocking issues it raised, tokens and cost), the
workflow's cumulative cost, the blocking issues of the latest review that are still unresolved,
the feature branch, and the lineage ids of the story, the design and every engineering run and
review.

Compact on purpose: ids and short strings, never diffs or logs. Everything is copied from the
structured fields of stored artefacts; nothing is generated. One report lineage per workflow; a
second escalation is a new *version* that covers all iterations so far.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from gtaf_factory.schemas.base import ArtefactContentModel
from gtaf_factory.schemas.enums import ReviewDecision

ESCALATION_REPORT_SCHEMA = "escalation-report/1"


#: Why a workflow was handed to a human.
EscalationReasonValue = Literal["iteration_limit_reached", "reviewer_requested_intervention"]


class BlockingIssueRef(ArtefactContentModel):
    """A blocking issue a review raised, in one line."""

    id: str = Field(min_length=1, max_length=20)
    summary: str = Field(max_length=200)


class IterationEntry(ArtefactContentModel):
    """One engineering iteration and what came of it."""

    iteration: int = Field(ge=1)
    engineering_run_id: str = Field(description="ENGINEERING_RUN lineage id.")
    engineering_run_version: int = Field(ge=1)
    engineering_run_status: str = Field(description="SUCCEEDED or FAILED.")
    commit_sha: str | None = None
    ci_result_id: str | None = Field(default=None, description="CI_RESULT lineage id.")
    ci_result_version: int | None = Field(default=None, ge=1)
    ci_outcome: str | None = Field(default=None, description="passed, failed or error.")
    review_id: str | None = Field(default=None, description="REVIEW_REPORT lineage id.")
    review_version: int | None = Field(default=None, ge=1)
    review_decision: ReviewDecision | None = None
    blocking_issues: list[BlockingIssueRef] = Field(max_length=30)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)


class Totals(ArtefactContentModel):
    """Everything the workflow has spent so far, all agents."""

    executions: int = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)


class UnresolvedIssue(ArtefactContentModel):
    """A blocking issue of the latest review, from its structured fields."""

    id: str = Field(min_length=1, max_length=20)
    category: str | None = None
    severity: str | None = None
    location: str | None = Field(default=None, max_length=200)
    description: str = Field(max_length=600)
    suggested_fix: str | None = Field(default=None, max_length=400)


class EscalationReportArtefact(ArtefactContentModel):
    """Content schema for an ``ESCALATION_REPORT`` artefact."""

    schema_version: Literal["escalation-report/1"] = "escalation-report/1"
    workflow_id: str = Field(min_length=1)
    reason: EscalationReasonValue
    outcome: Literal["human_intervention_required", "failed"] = Field(
        description=(
            "What the workflow became: normally human_intervention_required; failed only when "
            "the policy's review_loop.on_exhaustion says so for a reached limit."
        )
    )
    # The limit: the policy's value, what humans granted, and what that allows in all.
    max_engineering_iterations: int = Field(ge=1)
    granted_iterations: int = Field(ge=0)
    allowed_iterations: int = Field(ge=1)
    iteration_count: int = Field(ge=0, description="Times the workflow was sent back so far.")
    current_iteration: int = Field(ge=1, description="The latest engineering run's iteration.")
    branch: str | None = None
    # What a human needs to inspect everything (lineage ids, resolvable via the artefact store).
    source_story_id: str | None = None
    source_design_id: str | None = None
    engineering_run_ids: list[str] = Field(min_length=1, max_length=20)
    review_ids: list[str] = Field(max_length=20)
    iterations: list[IterationEntry] = Field(min_length=1, max_length=20)
    totals: Totals
    unresolved_blocking_issues: list[UnresolvedIssue] = Field(max_length=30)
