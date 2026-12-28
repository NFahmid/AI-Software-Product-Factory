"""Validated, focused input types for the Design Agent."""

import uuid
from dataclasses import dataclass, field
from typing import Any

from gtaf_factory.agents.common.attachments import RequestAttachments
from gtaf_factory.agents.common.project_context import ProjectContext
from gtaf_factory.schemas.user_story import UserStoryArtefact


@dataclass(frozen=True, slots=True)
class DesignContext:
    """Optional context explicitly relevant to one User Story."""

    product_context: str | None = None
    technical_constraints: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    source_artefact_ids: list[uuid.UUID] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DesignRevisionContext:
    """A person's request to change the design the Design Agent produced.

    Supplements the original input (the story and project context are passed unchanged): it adds
    what the agent produced last time and what the person said should change, so the agent revises
    instead of starting over. ``previous_design`` is the exact content the person was looking at.
    ``design_artefact_id`` is the lineage the revised design becomes the next version of.
    """

    previous_design: dict[str, Any]
    design_artefact_id: uuid.UUID
    comment: str


@dataclass(frozen=True, slots=True)
class DesignAgentInput:
    """The approved User Story and its narrowly scoped supporting context."""

    story: dict[str, Any]
    source_story_id: uuid.UUID
    source_story_version: int
    context: DesignContext = field(default_factory=DesignContext)
    #: The Design slice of the profile pinned to the workflow; None when there is none.
    project_context: ProjectContext | None = None
    #: The existing pages and components closest to the story, verbatim (``ui_references``).
    reference_files: str = ""
    #: What the code does today in the area the story changes, found by reading it before this
    #: design (``gtaf_factory.orchestrator.investigation``); empty when the investigation could not be made.
    investigation: str = ""
    #: Set when a person sent the previous design back; None for a first run.
    revision: DesignRevisionContext | None = None
    #: The files the person attached to the request; None when there are none.
    attachments: RequestAttachments | None = None

    def __post_init__(self) -> None:
        UserStoryArtefact.model_validate(self.story)
        if self.source_story_version < 1:
            raise ValueError("source_story_version must be at least 1")
