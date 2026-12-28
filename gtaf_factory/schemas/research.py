"""Research artefact schema (SRS §3 FR-15, artefact type ``RESEARCH``).

A Research artefact is the root of the traceability chain
(Research -> Opportunity -> User Story -> Design -> Review, see
docs/architecture.md §7) — it has no artefact-reference fields of its
own, only a stable human-readable ID that downstream schemas cite via
``source_research_ids``.
"""

from pydantic import Field

from gtaf_factory.schemas.base import ArtefactContentModel
from gtaf_factory.schemas.enums import ConfidenceLevel


class SourceReference(ArtefactContentModel):
    """A single evidence source backing a research finding."""

    description: str = Field(..., min_length=1, description="What the source is/shows.")
    url: str | None = Field(default=None, description="Link to the source, if any.")


class ResearchArtefact(ArtefactContentModel):
    """Content schema for a ``RESEARCH`` artefact.

    Required fields per the SRS: problem, evidence, affected users,
    confidence, opportunities, source references.
    """

    research_id: str = Field(
        ..., pattern=r"^R-\d{3,}$", description="Stable human-readable ID, e.g. 'R-001'."
    )
    problem: str = Field(..., min_length=1, description="The underlying user/business problem.")
    evidence: list[str] = Field(
        ..., min_length=1, description="Observed facts/data supporting the problem statement."
    )
    affected_users: list[str] = Field(
        ..., min_length=1, description="User segments/roles affected by the problem."
    )
    confidence: ConfidenceLevel = Field(
        ..., description="Confidence in the findings: low, medium, or high."
    )
    opportunities: list[str] = Field(
        default_factory=list,
        description="Candidate directions worth exploring, not yet committed solutions.",
    )
    source_references: list[SourceReference] = Field(
        ..., min_length=1, description="Evidence sources backing this research."
    )
