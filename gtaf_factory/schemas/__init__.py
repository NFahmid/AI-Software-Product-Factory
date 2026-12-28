"""Artefact content schemas — the contracts between agents.

Each module defines a Pydantic model validating the ``Artefact.content``
JSONB payload (see database/models/artefact.py) for one
``ArtefactType``. These are the *canonical* schema definitions; JSON
Schema (for tooling/interop) is derived from them via
``BaseModel.model_json_schema()`` rather than hand-maintained
separately, per the "do not create two competing sources of truth"
constraint.

``ARTEFACT_SCHEMAS`` and ``REFERENCE_FIELDS`` are consumed by
``gtaf_factory.orchestrator.validation`` — the schema layer itself stays free of any
validator/database concerns (docs/architecture.md §1.3: "schema
validation happens in the validation layer before persistence").
"""

from collections.abc import Callable
from typing import Any

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.schemas.base import ArtefactContentModel
from gtaf_factory.schemas.ci_result import CiResultArtefact
from gtaf_factory.schemas.design import DesignArtefact
from gtaf_factory.schemas.escalation_report import EscalationReportArtefact
from gtaf_factory.schemas.evaluation_report import EvaluationReportArtefact
from gtaf_factory.schemas.human_feedback import HumanFeedbackArtefact
from gtaf_factory.schemas.improvement_proposal import ImprovementProposalArtefact
from gtaf_factory.schemas.merge_request import MergeRequestArtefact
from gtaf_factory.schemas.mr_review_feedback import MrReviewFeedbackArtefact
from gtaf_factory.schemas.product_opportunity import ProductOpportunityArtefact
from gtaf_factory.schemas.research import ResearchArtefact
from gtaf_factory.schemas.review import ReviewArtefact, ReviewArtefactV1, review_model_for
from gtaf_factory.schemas.self_improvement_run import SelfImprovementRunArtefact
from gtaf_factory.schemas.user_story import UserStoryArtefact

ARTEFACT_SCHEMAS: dict[ArtefactType, type[ArtefactContentModel]] = {
    ArtefactType.RESEARCH: ResearchArtefact,
    ArtefactType.PRODUCT_OPPORTUNITY: ProductOpportunityArtefact,
    ArtefactType.USER_STORY: UserStoryArtefact,
    ArtefactType.DESIGN: DesignArtefact,
    ArtefactType.CI_RESULT: CiResultArtefact,
    ArtefactType.REVIEW_REPORT: ReviewArtefact,
    ArtefactType.ESCALATION_REPORT: EscalationReportArtefact,
    ArtefactType.HUMAN_FEEDBACK: HumanFeedbackArtefact,
    ArtefactType.MERGE_REQUEST: MergeRequestArtefact,
    ArtefactType.MR_REVIEW_FEEDBACK: MrReviewFeedbackArtefact,
    ArtefactType.EVALUATION_REPORT: EvaluationReportArtefact,
    ArtefactType.IMPROVEMENT_PROPOSAL: ImprovementProposalArtefact,
    ArtefactType.SELF_IMPROVEMENT_RUN: SelfImprovementRunArtefact,
}
"""Maps each artefact type with a finalized schema to its (current) model."""

SCHEMA_RESOLVERS: dict[ArtefactType, Callable[[dict[str, Any]], type[ArtefactContentModel]]] = {
    ArtefactType.REVIEW_REPORT: review_model_for,
}
"""Artefact types whose content is versioned: picks the schema a stored content was written under.

Types not listed here have one schema, ``ARTEFACT_SCHEMAS[type]``."""


def resolve_schema(
    artefact_type: ArtefactType, content: dict[str, Any]
) -> type[ArtefactContentModel]:
    """The model ``content`` must be validated against (versioned types look at the content)."""
    resolver = SCHEMA_RESOLVERS.get(artefact_type)
    if resolver is not None:
        return resolver(content)
    return ARTEFACT_SCHEMAS[artefact_type]


REFERENCE_FIELDS: dict[ArtefactType, tuple[str, ...]] = {
    ArtefactType.RESEARCH: (),
    ArtefactType.PRODUCT_OPPORTUNITY: ("source_research_ids",),
    ArtefactType.USER_STORY: ("source_opportunity_ids", "source_research_ids"),
    ArtefactType.DESIGN: ("source_story_id", "source_artefact_ids"),
    ArtefactType.CI_RESULT: ("source_engineering_run_id",),
    ArtefactType.ESCALATION_REPORT: (
        "source_story_id",
        "source_design_id",
        "engineering_run_ids",
        "review_ids",
    ),
    ArtefactType.HUMAN_FEEDBACK: ("source_merge_request_id", "source_review_id"),
    ArtefactType.MR_REVIEW_FEEDBACK: ("source_merge_request_id",),
    ArtefactType.EVALUATION_REPORT: (
        "source_engineering_run_id",
        "source_review_id",
        "source_merge_request_id",
    ),
    ArtefactType.IMPROVEMENT_PROPOSAL: ("source_evaluation_ids",),
    ArtefactType.SELF_IMPROVEMENT_RUN: ("source_proposal_id",),
    ArtefactType.MERGE_REQUEST: (
        "source_story_id",
        "source_design_id",
        "source_engineering_run_id",
        "source_ci_result_id",
        "source_review_id",
    ),
    ArtefactType.REVIEW_REPORT: (
        "source_engineering_run_id",
        # review/2 only; a review/1 content has none of these and the check skips absent fields
        "source_story_id",
        "source_design_id",
        "source_ci_result_id",
    ),
}
"""Field names on each schema that hold artefact-lineage references.

A ``list[str]`` field lists lineage-reference IDs one per entry; a
``str`` field is itself a single lineage-reference ID. This drives
``gtaf_factory.orchestrator.validation.reference_validator`` — kept as a separate,
declarative table (rather than a Pydantic field annotation/marker) so
schema modules stay free of any validator-specific concept, per
"Avoid tightly coupling the JSON schema itself" in the task brief.
"""

__all__ = [
    "ARTEFACT_SCHEMAS",
    "REFERENCE_FIELDS",
    "SCHEMA_RESOLVERS",
    "ArtefactContentModel",
    "CiResultArtefact",
    "DesignArtefact",
    "EscalationReportArtefact",
    "EvaluationReportArtefact",
    "ImprovementProposalArtefact",
    "MergeRequestArtefact",
    "MrReviewFeedbackArtefact",
    "ProductOpportunityArtefact",
    "ResearchArtefact",
    "ReviewArtefact",
    "ReviewArtefactV1",
    "SelfImprovementRunArtefact",
    "UserStoryArtefact",
    "resolve_schema",
]
