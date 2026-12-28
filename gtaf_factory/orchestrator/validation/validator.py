"""Reusable artefact validation entry point.

``ArtefactValidator.validate`` is the single mechanism every future
agent uses to validate its output before it becomes an ``Artefact``
row, per the task's required flow:

    Agent -> Reusable Validation Layer -> Validated Artefact -> Artefact Store

Structural validation (schema_validator) always runs. Referential
validation (reference_validator) only runs when the caller provides a
repository via ``context`` — this keeps the validator usable in
contexts with no database access (e.g. a unit test validating a fixture)
while still supporting full validation when one is available, per
"Design the result so a future PM Agent can do: ... Validator ...
Invalid ... PM Correction/Retry" in the task brief; this class detects
and describes invalidity, it never corrects it.
"""

from dataclasses import dataclass, field
from typing import Any

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.validation.ambiguity_validator import validate_ambiguity
from gtaf_factory.orchestrator.validation.design_ui_validator import validate_design_ui
from gtaf_factory.orchestrator.validation.design_validator import validate_design_semantics
from gtaf_factory.orchestrator.validation.grounding_validator import validate_story_grounding
from gtaf_factory.orchestrator.validation.reference_validator import (
    ArtefactExistenceCheck,
    validate_references,
)
from gtaf_factory.orchestrator.validation.request_coverage_validator import (
    validate_request_coverage,
)
from gtaf_factory.orchestrator.validation.schema_validator import validate_structure
from gtaf_factory.orchestrator.validation.validation_models import ValidationResult
from gtaf_factory.schemas.repo_profile import GroundingFacts


@dataclass(frozen=True, slots=True)
class ValidationContext:
    """Optional context for a validation call.

    ``artefact_repository`` is any object satisfying
    ``ArtefactExistenceCheck`` (e.g. ``ArtefactService``); when omitted,
    reference validation is skipped rather than failed (see
    ``reference_validator.validate_references``).
    """

    artefact_repository: ArtefactExistenceCheck | None = field(default=None)
    source_story: dict[str, Any] | None = field(default=None)
    expected_source_story_id: str | None = field(default=None)
    expected_source_story_version: int | None = field(default=None)
    #: The pinned profile's style facts (``StyleFacts.model_dump()``): a design's
    #: ``ui_consistency`` is checked against them. None skips that check.
    design_style: dict[str, Any] | None = field(default=None)
    #: The pinned profile's grounding facts: a story's cited ids must exist and its overlaps must
    #: be stated. None skips that check.
    grounding: GroundingFacts | None = field(default=None)
    #: The user's request, for the check that every ambiguous sentence of it is asked about.
    request_text: str | None = field(default=None)
    #: True: the story's ``requirements`` must account for the request (see
    #: ``request_coverage_validator``); the story checks also run on a revision.
    request_coverage: bool = field(default=False)
    #: False on the last attempt: the checks that ask for more than the structure needs let a
    #: story through then, so a story that is otherwise right is not lost to them.
    strict: bool = field(default=True)


class ArtefactValidator:
    """Validates a candidate artefact payload against its registered schema."""

    def validate(
        self,
        artefact_type: ArtefactType,
        payload: str | bytes | dict[str, Any],
        context: ValidationContext | None = None,
    ) -> ValidationResult:
        """Structurally (and, when possible, referentially) validate ``payload``.

        Runs structural validation first; if it fails, referential
        validation is skipped entirely (there is no trustworthy content
        to check references against) and only the structural errors are
        returned. Errors from both passes are otherwise combined into a
        single ``ValidationResult`` so a caller sees every problem at once.
        """
        structural_result, validated_content = validate_structure(artefact_type, payload)
        if not structural_result.valid or validated_content is None:
            return structural_result

        context = context or ValidationContext()
        if artefact_type == ArtefactType.DESIGN:
            semantic_result = validate_design_semantics(
                validated_content,
                source_story=context.source_story,
                expected_source_story_id=context.expected_source_story_id,
                expected_source_story_version=context.expected_source_story_version,
            )
            if not semantic_result.valid:
                return semantic_result
            ui_result = validate_design_ui(validated_content, context.design_style)
            if not ui_result.valid:
                return ui_result
        if artefact_type == ArtefactType.USER_STORY:
            story_result = _validate_story(validated_content, context)
            if not story_result.valid:
                return story_result
        reference_result = validate_references(
            artefact_type, validated_content, context.artefact_repository
        )
        if reference_result.valid:
            return ValidationResult.ok()
        return reference_result


def _validate_story(content: dict[str, Any], context: ValidationContext) -> ValidationResult:
    """The checks a story must pass beyond its schema, all errors at once (one retry fixes them)."""
    results = []
    if context.grounding is not None:
        results.append(validate_story_grounding(content, context.grounding, strict=context.strict))
    if context.request_coverage:
        results.append(validate_request_coverage(content, strict=context.strict))
    if context.request_text:
        results.append(validate_ambiguity(content, context.request_text, strict=context.strict))
    errors = [error for result in results for error in result.errors]
    return ValidationResult.failed(errors) if errors else ValidationResult.ok()
