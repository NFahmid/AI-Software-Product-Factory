"""Upstream blame localization and factory improvement proposal (``IMPROVEMENT_PROPOSAL``)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from gtaf_factory.schemas.base import ArtefactContentModel

IMPROVEMENT_PROPOSAL_SCHEMA = "improvement-proposal/1"

BlamedStage = Literal[
    "repo_profile",
    "pm",
    "investigation",
    "design",
    "engineer",
    "reviewer",
    "validation",
]
FixTier = Literal["validator", "prompt", "agent_code"]
ProposalSeverity = Literal["critical", "important", "minor"]


class ProposedFileChange(ArtefactContentModel):
    """A concrete planned modification to a factory source, prompt, validator, or test file."""

    path: str = Field(min_length=3, max_length=300)
    action: Literal["create", "modify"]
    rationale: str = Field(min_length=5, max_length=1000)


class ImprovementProposalArtefact(ArtefactContentModel):
    """Content schema for an ``IMPROVEMENT_PROPOSAL`` artefact."""

    schema_version: Literal["improvement-proposal/1"] = "improvement-proposal/1"
    root_cause_category: str = Field(min_length=3, max_length=120)
    blamed_stage: BlamedStage
    fix_tier: FixTier
    severity: ProposalSeverity
    headline: str = Field(min_length=5, max_length=240)
    root_cause_analysis: str = Field(min_length=10, max_length=3000)
    proposed_fix_spec: str = Field(min_length=10, max_length=4000)
    test_plan: str = Field(min_length=10, max_length=2000)
    target_files: list[ProposedFileChange] = Field(min_length=1, max_length=15)
    source_workflow_ids: list[str] = Field(min_length=1, max_length=25)
    source_evaluation_ids: list[str] = Field(min_length=1, max_length=25)
    # The waiting findings this proposal was written from (empty on older proposals).
    source_finding_ids: list[str] = Field(default_factory=list, max_length=25)
    user_guidance: str = Field(default="", max_length=2000)
