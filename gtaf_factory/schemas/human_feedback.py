"""Human feedback on a delivered change (WS7; artefact type ``HUMAN_FEEDBACK``).

What a person found after the factory said the change was done: the audit of six Flutter merge
requests found every defect on a device or in review, after the factory had passed all six. Stored
per workflow so ``factory audit`` can count escaped defects by stage and the golden evals can grow
from real cases. Written by ``factory feedback``; never by a model.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, StrictInt

from gtaf_factory.schemas.base import ArtefactContentModel

HUMAN_FEEDBACK_SCHEMA = "human-feedback/1"

#: What the person decided about the change.
FeedbackVerdict = Literal["merged", "merged_with_fixes", "changes_requested", "rejected"]
#: The pipeline stage that should have caught the defect.
DefectStage = Literal["story", "design", "engineering", "tests", "review", "delivery", "unknown"]
DefectSeverity = Literal["blocker", "major", "minor"]


class EscapedDefect(ArtefactContentModel):
    """One defect the factory let through."""

    summary: str = Field(min_length=3, max_length=300)
    stage: DefectStage = "unknown"
    severity: DefectSeverity = "major"
    path: str | None = Field(default=None, max_length=300)


class HumanFeedbackArtefact(ArtefactContentModel):
    """Content schema for a ``HUMAN_FEEDBACK`` artefact."""

    schema_version: Literal["human-feedback/1"]
    workflow_id: str
    actor: str = Field(min_length=1, max_length=200)
    verdict: FeedbackVerdict
    score: StrictInt | None = Field(default=None, ge=0, le=100)
    defects: list[EscapedDefect] = Field(default_factory=list, max_length=50)
    note: str = Field(default="", max_length=4000)
    source_merge_request_id: str | None = None
    source_review_id: str | None = None
