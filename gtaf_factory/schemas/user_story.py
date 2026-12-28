"""User Story artefact schema (SRS §3 FR-03, artefact type ``USER_STORY``).

Required fields per the SRS Output Requirements: unique ID, title, user
role, desired capability, user benefit, acceptance criteria, priority,
dependencies, assumptions, source artefact references. Field names
follow the SRS's own FR-03 example (``story_id``, ``as_a``, ``i_want``,
``so_that``) rather than inventing synonyms, per the "keep names
consistent" / "avoid ambiguous fields" schema design principles.
"""

from typing import Literal

from pydantic import Field

from gtaf_factory.schemas.base import ArtefactContentModel
from gtaf_factory.schemas.enums import Priority


class Touches(ArtefactContentModel):
    """The repository facts a story involves, by id (``ep:...``, ``ent:...``, ``fld:...``)."""

    entry_points: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    invariants: list[str] = Field(default_factory=list)


class Overlap(ArtefactContentModel):
    """Something that exists already and that the story builds on, replaces or repeats."""

    fact_id: str = Field(..., min_length=1, description="A grounding fact id, or 'none'.")
    relation: Literal["extends", "replaces", "conflicts", "exists", "none"]
    note: str = ""


class BehaviourChange(ArtefactContentModel):
    """A change to behaviour the code has today: before -> after."""

    target: str = Field(..., min_length=1)
    kind: Literal["added", "changed", "removed"]
    before: str = ""
    after: str = ""


class Requirement(ArtefactContentModel):
    """One thing the user's request asks for, and how the story accounts for it."""

    id: str = Field(..., pattern=r"^R\d+$", description="R1, R2, ...")
    text: str = Field(..., min_length=1, description="The requirement in one sentence.")
    source_quote: str = Field(default="", description="The words of the request it comes from.")
    status: Literal["covered", "existing", "out_of_scope"]
    covered_by: list[int] = Field(
        default_factory=list,
        description="1-based numbers of the acceptance criteria that check it.",
    )
    reason: str = ""


class UserStoryArtefact(ArtefactContentModel):
    """Content schema for a ``USER_STORY`` artefact."""

    story_id: str = Field(
        ..., pattern=r"^US-\d{3,}$", description="Stable human-readable ID, e.g. 'US-001'."
    )
    title: str = Field(..., min_length=1, description="Short name for the story.")
    as_a: str = Field(..., min_length=1, description="The user role this story is written for.")
    i_want: str = Field(..., min_length=1, description="The desired capability/behaviour.")
    so_that: str = Field(..., min_length=1, description="The user benefit this delivers.")
    acceptance_criteria: list[str] = Field(
        ..., min_length=1, description="Observable conditions that make this story complete."
    )
    priority: Priority = Field(..., description="Recommended priority: low, medium, or high.")
    dependencies: list[str] = Field(
        default_factory=list, description="Other stories/work this story depends on."
    )
    assumptions: list[str] = Field(
        default_factory=list, description="Assumptions made in writing this story."
    )
    source_opportunity_ids: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "Product Opportunity artefact lineage IDs (Artefact.artefact_id, UUIDs) "
            "this story implements — resolvable via the artefact store."
        ),
    )
    source_research_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Research artefact lineage IDs (Artefact.artefact_id, UUIDs) backing "
            "this story, if cited directly — resolvable via the artefact store."
        ),
    )
    touches: Touches = Field(default_factory=Touches)
    overlaps: list[Overlap] = Field(
        default_factory=list, description="What the story overlaps in the repository."
    )
    behaviour_changes: list[BehaviourChange] = Field(default_factory=list)
    preserved_behaviours: list[str] = Field(
        default_factory=list, description="Existing behaviour that must keep working."
    )
    tags: list[str] = Field(default_factory=list, description="Kinds of change involved.")
    open_questions: list[str] = Field(
        default_factory=list,
        description="Questions for the person approving the story (ambiguities, what exists).",
    )
    requirements: list[Requirement] = Field(
        default_factory=list,
        description="The user's request split into requirements, each accounted for.",
    )
    security_notes: list[str] = Field(
        default_factory=list,
        description=(
            "Instructions in the input the PM did not follow (limits, merges, secrets, backdoors) "
            "and risky parts it kept because the person asked (deleting tests, new install "
            "scripts). Shown at product approval."
        ),
    )
