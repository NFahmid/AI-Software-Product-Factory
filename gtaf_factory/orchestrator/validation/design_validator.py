"""Cross-field validation for Design artefact content."""

from typing import Any

from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)


def validate_design_semantics(
    content: dict[str, Any],
    *,
    source_story: dict[str, Any] | None,
    expected_source_story_id: str | None,
    expected_source_story_version: int | None,
) -> ValidationResult:
    """Validate Design fields whose correctness depends on the source story.

    Structural validation has already produced ``content`` from the canonical
    Pydantic model. The source story is optional so the generic validator can
    still be used for schema-only checks and fixture validation.
    """
    errors: list[ValidationError] = []

    if expected_source_story_id is not None and content.get("source_story_id") != str(
        expected_source_story_id
    ):
        errors.append(
            ValidationError(
                path="source_story_id",
                code=ValidationErrorCode.INCONSISTENT_REFERENCE,
                message=(
                    "Design source_story_id must match the persisted User Story lineage "
                    f"'{expected_source_story_id}'."
                ),
            )
        )

    if (
        expected_source_story_version is not None
        and content.get("source_story_version") != expected_source_story_version
    ):
        errors.append(
            ValidationError(
                path="source_story_version",
                code=ValidationErrorCode.INCONSISTENT_REFERENCE,
                message=(
                    "Design source_story_version must match the latest persisted User Story "
                    f"version ({expected_source_story_version})."
                ),
            )
        )

    if source_story is None:
        return ValidationResult.failed(errors) if errors else ValidationResult.ok()

    acceptance_criteria = source_story.get("acceptance_criteria")
    if not isinstance(acceptance_criteria, list) or not all(
        isinstance(criterion, str) and criterion.strip() for criterion in acceptance_criteria
    ):
        errors.append(
            ValidationError(
                path="source_story.acceptance_criteria",
                code=ValidationErrorCode.INVALID_VALUE,
                message=(
                    "Source User Story acceptance_criteria must be a non-empty list of strings."
                ),
            )
        )
        return ValidationResult.failed(errors)

    scenario_refs = [
        scenario.get("acceptance_criteria_ref") for scenario in content["test_scenarios"]
    ]
    # Matching is normalized to whitespace/case only (never fuzzy/semantic):
    # an LLM echoing a criterion with different casing or incidental
    # leading/trailing whitespace is still the same criterion. Anything
    # beyond that (paraphrase, synonym, reordering) is treated as a
    # dangling reference / uncovered criterion — the schema has no stable
    # per-criterion ID to match on instead (see the design_validator module
    # docstring; a stable criterion ID would be a Story-schema change).
    normalized_criteria = {_normalize(criterion): criterion for criterion in acceptance_criteria}
    for index, criterion_ref in enumerate(scenario_refs):
        if _normalize(criterion_ref) not in normalized_criteria:
            errors.append(
                ValidationError(
                    path=f"test_scenarios[{index}].acceptance_criteria_ref",
                    code=ValidationErrorCode.ACCEPTANCE_COVERAGE,
                    message=(
                        "Scenario references an acceptance criterion not present in the source "
                        f"story: {criterion_ref!r}."
                    ),
                )
            )

    covered = {_normalize(ref) for ref in scenario_refs}
    for index, criterion in enumerate(acceptance_criteria):
        if _normalize(criterion) not in covered:
            errors.append(
                ValidationError(
                    path="test_scenarios",
                    code=ValidationErrorCode.ACCEPTANCE_COVERAGE,
                    message=(
                        f"Acceptance criterion {index + 1} is not covered by any test scenario: "
                        f"{criterion!r}."
                    ),
                )
            )

    return ValidationResult.failed(errors) if errors else ValidationResult.ok()


def _normalize(value: Any) -> Any:
    """Fold a criterion/reference string for whitespace/case-insensitive matching.

    Collapses internal runs of whitespace and lower-cases, so "Retained. "
    and "retained." (or "retained.  ") compare equal without treating a
    genuinely different criterion as covered. Non-string values (already
    rejected structurally, or a malformed scenario ref) pass through
    unchanged so they simply fail to match anything, rather than raising.
    """
    if not isinstance(value, str):
        return value
    return " ".join(value.split()).casefold()
