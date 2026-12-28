"""Review artefact schemas (SRS §3 FR-11 and §11, artefact type ``REVIEW_REPORT``).

Two versions exist side by side. Stored artefacts are never rewritten, so a review written under
an older version stays valid under the schema it was written with:

* ``ReviewArtefactV1``: free-text issue lists, no schema version field.
  Frozen: nothing about it changes any more.
* ``ReviewArtefact`` (= ``ReviewArtefactV2``, ``schema_version: "review/2"``): one
  verdict per acceptance criterion, structured and actionable issues, test gaps and security
  concerns, the artefact references it judged, and the Reviewer's independence record.

``review_model_for`` picks the version of a stored content dict: no ``schema_version`` means v1.
The validation layer (``gtaf_factory.orchestrator.validation``) uses it, so v1 and v2 reviews both validate.

The v2 content has two parts with different authors:

* ``ReviewFindings`` is what the **model** writes: the decision and everything that justifies it.
  Nothing else is asked of the model, so no token is spent on fields code can fill in.
* ``ReviewArtefact`` adds what the **orchestration layer** stamps on it: ids, iteration, the
  artefacts and versions judged, and which model reviewed and which one wrote the code.

Cross-field rules JSON Schema cannot express (every criterion covered exactly once, ``passed``
against an unmet criterion, references that exist in the review context, unique issue ids) live in
``gtaf_factory.agents.reviewer.validator``. The JSON Schema files in this directory are generated from these
models (``python -m gtaf_factory.schemas.review_export``); a test fails when they drift.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt, StringConstraints, field_validator

from gtaf_factory.schemas.base import ArtefactContentModel
from gtaf_factory.schemas.enums import (
    CriterionVerdict,
    FindingSeverity,
    IssueCategory,
    ReviewDecision,
)

REVIEW_SCHEMA_V2 = "review/2"
CURRENT_REVIEW_SCHEMA = REVIEW_SCHEMA_V2

# Limits keep one review small enough to feed back to the Engineering Agent (NFR-07).
MAX_CRITERIA = 30
MAX_FINDINGS = 20
MAX_REFS = 5

CriterionId = Annotated[str, StringConstraints(pattern=r"^AC\d{1,2}$")]
FindingId = Annotated[str, StringConstraints(pattern=r"^[A-Z]{1,3}-?\d{1,3}$")]


class ReviewArtefactV1(ArtefactContentModel):
    """Content schema of a ``REVIEW_REPORT`` written before ``review/2`` (frozen).

    Field names and the ``decision`` enum follow the SRS's own FR-11 example exactly;
    ``security_concerns`` was added later, and ``source_engineering_run_id``
    establishes the Implementation -> Review traceability link.
    """

    review_id: str = Field(
        ..., pattern=r"^REV-\d{3,}$", description="Stable human-readable ID, e.g. 'REV-001'."
    )
    decision: ReviewDecision = Field(
        ..., description="Allowed decisions: passed, changes_required, failed."
    )
    blocking_issues: list[str] = Field(
        default_factory=list, description="Issues that must be fixed before this can pass."
    )
    non_blocking_issues: list[str] = Field(
        default_factory=list, description="Issues worth noting but not blocking."
    )
    test_gaps: list[str] = Field(
        default_factory=list, description="Missing or insufficient test coverage identified."
    )
    security_concerns: list[str] = Field(
        default_factory=list, description="Security issues identified during review."
    )
    summary: str = Field(..., min_length=1, description="Overall review summary.")
    source_engineering_run_id: str = Field(
        ...,
        description=(
            "The Engineering Run's artefact lineage ID (Artefact.artefact_id, a UUID) "
            "this review evaluates — resolvable via the artefact store."
        ),
    )


# ----- review/2: what the model writes -----------------------------------------------------------


class CriterionResult(ArtefactContentModel):
    """The verdict on one acceptance criterion, with the evidence for it."""

    criterion_id: CriterionId = Field(
        description="AC1, AC2, ...: the number of the criterion in the review request."
    )
    verdict: CriterionVerdict
    evidence: str = Field(
        min_length=5, max_length=300, description="Why: what the diff or CI result shows."
    )
    evidence_refs: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        max_length=MAX_REFS,
        description=(
            "Where the evidence is: a changed file, optionally with a line or range "
            "('app.py:12-20'), or a CI check name. Required for 'met'."
        ),
    )


class ReviewIssue(ArtefactContentModel):
    """A defect or weakness the Engineering Agent can act on without seeing anything else."""

    id: FindingId = Field(description="Unique within the review, e.g. 'B1' or 'N2'.")
    category: IssueCategory
    severity: FindingSeverity
    description: str = Field(
        min_length=10, max_length=600, description="What is wrong, precisely, and why it matters."
    )
    location: str | None = Field(
        default=None,
        max_length=200,
        description="A changed file, optionally with a line or range ('app.py:42'), if any.",
    )
    suggested_fix: str = Field(
        min_length=10, max_length=400, description="A concrete change that would resolve it."
    )


class TestGap(ArtefactContentModel):
    """Behaviour that no test demonstrates."""

    __test__ = False  # not a pytest class

    id: FindingId
    behaviour: str = Field(
        min_length=10, max_length=300, description="The behaviour that is untested."
    )
    criterion_id: CriterionId | None = Field(
        default=None, description="The acceptance criterion it belongs to, if one."
    )
    blocking: StrictBool = Field(
        description="True when the missing test must exist before this passes."
    )
    suggested_test: str = Field(
        min_length=10, max_length=300, description="The test to add: input and expected result."
    )


class SecurityConcern(ArtefactContentModel):
    """A security problem seen in the change."""

    id: FindingId
    description: str = Field(min_length=10, max_length=400)
    location: str | None = Field(default=None, max_length=200)
    blocking: StrictBool = Field(description="True when it must be fixed before this passes.")
    suggested_fix: str = Field(min_length=10, max_length=400)


class ReviewFindings(ArtefactContentModel):
    """What the Reviewer model writes (the output contract in the prompt)."""

    decision: ReviewDecision = Field(
        description="Allowed decisions: passed, changes_required, failed."
    )
    criteria_results: list[CriterionResult] = Field(
        min_length=1,
        max_length=MAX_CRITERIA,
        description="Exactly one entry per acceptance criterion of the story.",
    )
    # Required even when empty: a missing list is a malformed review, not "no issues".
    blocking_issues: list[ReviewIssue] = Field(max_length=MAX_FINDINGS)
    non_blocking_issues: list[ReviewIssue] = Field(max_length=MAX_FINDINGS)
    test_gaps: list[TestGap] = Field(max_length=MAX_FINDINGS)
    security_concerns: list[SecurityConcern] = Field(max_length=MAX_FINDINGS)
    summary: str = Field(min_length=1, max_length=1500, description="Overall judgement.")


# ----- review/2: what the orchestration layer adds ----------------------------------------------


class ReviewIndependence(ArtefactContentModel):
    """Which model reviewed and which one wrote the code (RQ4), as recorded at review time.

    The Engineering side comes from the Engineering run's own execution record, not from the
    current configuration. ``same_*`` is None when the Engineering side is unknown.
    """

    policy: Literal["require_different", "prefer_different", "allow_same"]
    reviewer_provider: str = Field(min_length=1, max_length=100)
    reviewer_model: str = Field(min_length=1, max_length=200)
    engineering_provider: str | None = Field(default=None, max_length=100)
    engineering_model: str | None = Field(default=None, max_length=200)
    same_provider: bool | None = None
    same_model: bool | None = None


class ReviewArtefact(ReviewFindings):
    """Content schema of a ``REVIEW_REPORT`` artefact, version ``review/2`` (the current one)."""

    schema_version: Literal["review/2"]
    review_id: str = Field(pattern=r"^REV-\d{3,}$", description="e.g. 'REV-001'.")
    workflow_id: str
    iteration: StrictInt = Field(ge=1, description="The engineering-review iteration reviewed.")
    # The artefacts judged, as lineage ids (Artefact.artefact_id) and the versions seen.
    source_story_id: str
    source_story_version: StrictInt = Field(ge=1)
    source_design_id: str
    source_design_version: StrictInt = Field(ge=1)
    source_engineering_run_id: str
    source_engineering_run_version: StrictInt = Field(ge=1)
    source_ci_result_id: str
    source_ci_result_version: StrictInt = Field(ge=1)
    independence: ReviewIndependence

    @field_validator(
        "workflow_id",
        "source_story_id",
        "source_design_id",
        "source_engineering_run_id",
        "source_ci_result_id",
    )
    @classmethod
    def _uuid(cls, value: str) -> str:
        try:
            uuid.UUID(value)
        except ValueError:
            raise ValueError("must be an artefact/workflow UUID") from None
        return value


ReviewArtefactV2 = ReviewArtefact

# The fields only the orchestration layer sets: whatever the model wrote for them is ignored.
PROVENANCE_FIELDS: frozenset[str] = frozenset(ReviewArtefact.model_fields) - frozenset(
    ReviewFindings.model_fields
)


def review_model_for(content: dict[str, Any]) -> type[ArtefactContentModel]:
    """The schema a stored review content was written under: no ``schema_version`` is v1."""
    if "schema_version" in content:
        return ReviewArtefact
    return ReviewArtefactV1


def blocking_counts(content: Mapping[str, Any]) -> tuple[int, int]:
    """``(defects, missing tests)`` among the findings that block a review.

    Kept apart because they mean different things: a defect says the change is wrong, a missing
    test says nobody has shown that it is right. Criteria judged ``not_met`` are not counted here
    (they are listed on their own); a blocking security concern is a defect.
    """

    def blocks(entry: Any) -> bool:
        return isinstance(entry, Mapping) and entry.get("blocking") is True

    issues = [
        i
        for i in content.get("blocking_issues") or []
        if not (isinstance(i, Mapping) and i.get("category") == "test_gap")
    ]
    tests = len(content.get("blocking_issues") or []) - len(issues)
    tests += sum(blocks(g) for g in content.get("test_gaps") or [])
    return len(issues) + sum(blocks(c) for c in content.get("security_concerns") or []), tests


def describe_blocking(content: Mapping[str, Any]) -> str:
    """``2 defects, 1 missing test`` (or ``nothing``), for one line of text."""
    defects, tests = blocking_counts(content)
    parts = [
        f"{n} {word}{'' if n == 1 else 's'}"
        for n, word in ((defects, "defect"), (tests, "missing test"))
        if n
    ]
    return ", ".join(parts) or "nothing"
