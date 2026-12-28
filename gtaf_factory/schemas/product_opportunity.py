"""Product Opportunity artefact schema (artefact type ``PRODUCT_OPPORTUNITY``).

Sits between Research and User Story in the traceability chain
(docs/architecture.md §7). The SRS does not enumerate opportunity
fields as explicitly as it does for User Story/Design/Review, so this
schema is kept intentionally small: it must (a) be traceable back to
the Research that motivated it and (b) carry enough structured
information for the PM workflow to derive User Stories from it,
without inventing fields the PM Agent cannot reasonably know at this
stage (e.g. no acceptance criteria here — that's the User Story's job).
"""

from pydantic import Field

from gtaf_factory.schemas.base import ArtefactContentModel
from gtaf_factory.schemas.enums import Priority


class ProductOpportunityArtefact(ArtefactContentModel):
    """Content schema for a ``PRODUCT_OPPORTUNITY`` artefact."""

    opportunity_id: str = Field(
        ..., pattern=r"^OPP-\d{3,}$", description="Stable human-readable ID, e.g. 'OPP-001'."
    )
    title: str = Field(..., min_length=1, description="Short name for the opportunity.")
    description: str = Field(
        ..., min_length=1, description="What the opportunity is and why it matters."
    )
    target_users: list[str] = Field(
        ..., min_length=1, description="User segments/roles this opportunity serves."
    )
    priority: Priority = Field(..., description="Recommended priority: low, medium, or high.")
    assumptions: list[str] = Field(
        default_factory=list, description="Assumptions made in proposing this opportunity."
    )
    source_research_ids: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "Research artefact lineage IDs (Artefact.artefact_id, UUIDs) this "
            "opportunity is derived from — resolvable via the artefact store."
        ),
    )
