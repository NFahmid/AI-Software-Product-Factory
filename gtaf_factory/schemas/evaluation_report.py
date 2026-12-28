"""Post-workflow requirement-anchored evaluation report (artefact type ``EVALUATION_REPORT``).

``evaluation-report/1`` judged only the diff against the request. ``evaluation-report/2`` judges the
whole workflow (request, PM, design, every attempt, CI, review, live run) and therefore also says
which factory stage caused each shortfall and how each stage did. v2 fields are optional so stored
v1 reports still validate.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictBool, StrictInt

from gtaf_factory.schemas.base import ArtefactContentModel

EVALUATION_REPORT_SCHEMA = "evaluation-report/1"
EVALUATION_REPORT_SCHEMA_V2 = "evaluation-report/2"

RequirementStatus = Literal["pass", "partial", "fail"]
FindingSeverity = Literal["critical", "important", "minor"]
FactoryStage = Literal[
    "repo_profile", "pm", "investigation", "design", "engineer", "validation", "reviewer"
]
LiveStatus = Literal["run_live", "not_run_live", "build_failed", "start_failed", "walk_failed"]


class RequirementCheck(ArtefactContentModel):
    """One atomic requirement extracted from the user's original problem statement."""

    requirement_id: str = Field(min_length=2, max_length=32)
    requirement: str = Field(min_length=3, max_length=600)
    status: RequirementStatus
    evidence: str = Field(min_length=3, max_length=1200)
    cited_files: list[str] = Field(default_factory=list, max_length=25)
    # v2: the factory stage that caused a partial/fail (None when it passed)
    stage_blame: FactoryStage | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=12)


class EvaluationFinding(ArtefactContentModel):
    """A concrete verified defect or gap observed in the target repository."""

    summary: str = Field(min_length=3, max_length=400)
    severity: FindingSeverity
    details: str = Field(min_length=3, max_length=1500)
    path: str | None = Field(default=None, max_length=300)
    line: StrictInt | None = Field(default=None, ge=1)
    # v2
    stage: FactoryStage | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=12)


class StageScore(ArtefactContentModel):
    """How well one factory stage did in this workflow (0 = caused the failure, 10 = flawless)."""

    stage: FactoryStage
    score: StrictInt = Field(ge=0, le=10)
    rationale: str = Field(min_length=3, max_length=800)


class EvaluationReportArtefact(ArtefactContentModel):
    """Content schema for an ``EVALUATION_REPORT`` artefact."""

    schema_version: Literal["evaluation-report/1", "evaluation-report/2"] = "evaluation-report/1"
    workflow_id: str
    repository: str = Field(min_length=1, max_length=600)
    local_repo_path: str | None = Field(default=None, max_length=1000)
    commit_sha: str | None = Field(default=None, max_length=64)
    base_sha: str | None = Field(default=None, max_length=64)
    score: StrictInt = Field(ge=0, le=100)
    meets_bar: StrictBool
    summary: str = Field(min_length=3, max_length=2000)
    requirements: list[RequirementCheck] = Field(default_factory=list, max_length=40)
    findings: list[EvaluationFinding] = Field(default_factory=list, max_length=50)
    unverified_claims_stripped: StrictInt = Field(default=0, ge=0)
    restored_cleanly: StrictBool = True
    source_engineering_run_id: str | None = None
    source_review_id: str | None = None
    source_merge_request_id: str | None = None
    # v2: whole-workflow judgement
    workflow_final_state: str | None = Field(default=None, max_length=64)
    stage_scores: list[StageScore] = Field(default_factory=list, max_length=7)
    live_status: LiveStatus | None = None
    live_summary: str | None = Field(default=None, max_length=4000)
    screenshots: list[str] = Field(default_factory=list, max_length=60)
    evidence_dir: str | None = Field(default=None, max_length=1000)
    judge_model: str | None = Field(default=None, max_length=200)
    cost_usd: float | None = Field(default=None, ge=0)
