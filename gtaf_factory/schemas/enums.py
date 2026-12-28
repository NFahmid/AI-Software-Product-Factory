"""Enumerated values shared across artefact schemas.

Kept separate from `gtaf_factory.database.models.artefact.ArtefactType` /
`ArtefactStatus` (SQLAlchemy enums governing persistence/lifecycle) —
these describe values *inside* an artefact's JSONB `content`, which the
schema layer owns per docs/architecture.md §1.3 ("schema validation
happens in the validation layer before persistence").
"""

import enum


class Priority(enum.StrEnum):
    """Recommended priority for a Product Opportunity or User Story (SRS FR-03)."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ConfidenceLevel(enum.StrEnum):
    """Confidence in a Research artefact's findings."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class ReviewDecision(enum.StrEnum):
    """Allowed Reviewer Agent decisions (SRS FR-11)."""

    PASSED = "passed"
    CHANGES_REQUIRED = "changes_required"
    FAILED = "failed"


class IssueSeverity(enum.StrEnum):
    """Severity of a single issue raised in a Review artefact."""

    BLOCKING = "blocking"
    NON_BLOCKING = "non_blocking"


class CriterionVerdict(enum.StrEnum):
    """Verdict on one acceptance criterion in a Review artefact (``review/2``)."""

    MET = "met"
    NOT_MET = "not_met"
    NOT_VERIFIABLE = "not_verifiable"


class IssueCategory(enum.StrEnum):
    """What kind of problem a Review issue is (``review/2``)."""

    FUNCTIONAL = "functional"
    TEST_GAP = "test_gap"
    DESIGN_DEVIATION = "design_deviation"
    SECURITY = "security"
    MAINTAINABILITY = "maintainability"


class FindingSeverity(enum.StrEnum):
    """How serious a Review issue is, independent of whether it blocks (``review/2``)."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
