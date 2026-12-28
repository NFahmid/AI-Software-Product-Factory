"""Tests for Design-specific source and acceptance coverage validation."""

import copy
import uuid

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.orchestrator.validation.validation_models import ValidationErrorCode
from tests.test_design_agent import valid_design

SOURCE_STORY_ID = str(uuid.uuid4())


def source_story() -> dict:
    return {
        "acceptance_criteria": [
            "The session moves to the selected date.",
            "Existing progress is retained.",
        ]
    }


def context() -> ValidationContext:
    return ValidationContext(
        source_story=source_story(),
        expected_source_story_id=SOURCE_STORY_ID,
        expected_source_story_version=3,
    )


def test_design_requires_every_acceptance_criterion_to_be_covered() -> None:
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    validation = ArtefactValidator().validate(
        ArtefactType.DESIGN,
        content,
        context(),
    )

    assert validation.valid is False
    assert any(error.code == ValidationErrorCode.ACCEPTANCE_COVERAGE for error in validation.errors)


def test_design_rejects_unknown_acceptance_criterion_reference() -> None:
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    content["test_scenarios"][0]["acceptance_criteria_ref"] = "Unknown criterion"
    validation = ArtefactValidator().validate(ArtefactType.DESIGN, content, context())

    assert validation.valid is False
    assert any(error.path.endswith("acceptance_criteria_ref") for error in validation.errors)


def test_design_rejects_inconsistent_source_story_id() -> None:
    content = valid_design()
    content["source_story_version"] = 3
    content["source_story_id"] = str(uuid.uuid4())
    validation = ArtefactValidator().validate(ArtefactType.DESIGN, content, context())

    assert validation.valid is False
    assert validation.errors[0].code == ValidationErrorCode.INCONSISTENT_REFERENCE


def test_design_accepts_complete_coverage() -> None:
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    second = copy.deepcopy(content["test_scenarios"][0])
    second["scenario_id"] = "DS-AT-002"
    second["acceptance_criteria_ref"] = "Existing progress is retained."
    content["test_scenarios"].append(second)

    validation = ArtefactValidator().validate(ArtefactType.DESIGN, content, context())

    assert validation.valid is True


def test_uncovered_criteria_are_each_reported_individually() -> None:
    """A story with several uncovered criteria gets one error per criterion,
    not a single aggregate count — so an LLM correction pass (or a human)
    can see exactly which ones are missing."""
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    content["test_scenarios"][0]["acceptance_criteria_ref"] = "Not in story"

    story = {
        "acceptance_criteria": [
            "The session moves to the selected date.",
            "Existing progress is retained.",
            "The user receives a confirmation.",
        ]
    }
    result = ArtefactValidator().validate(
        ArtefactType.DESIGN,
        content,
        ValidationContext(
            source_story=story,
            expected_source_story_id=SOURCE_STORY_ID,
            expected_source_story_version=3,
        ),
    )

    assert result.valid is False
    coverage_errors = [
        e for e in result.errors if e.code == ValidationErrorCode.ACCEPTANCE_COVERAGE
    ]
    messages = " ".join(e.message for e in coverage_errors)
    assert "The session moves to the selected date." in messages
    assert "Existing progress is retained." in messages
    assert "The user receives a confirmation." in messages
    # Three distinct uncovered-criterion errors, not one combined message.
    assert len([e for e in coverage_errors if e.path == "test_scenarios"]) == 3


def test_coverage_matching_is_case_and_whitespace_insensitive() -> None:
    """A scenario ref differing only by case or incidental whitespace from the
    story's criterion text still counts as covering it (matching
    is normalized to whitespace/case only, never fuzzy/semantic)."""
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    content["test_scenarios"][0]["acceptance_criteria_ref"] = (
        "  THE SESSION   moves to the selected date.  "
    )

    story = {"acceptance_criteria": ["The session moves to the selected date."]}
    result = ArtefactValidator().validate(
        ArtefactType.DESIGN,
        content,
        ValidationContext(
            source_story=story,
            expected_source_story_id=SOURCE_STORY_ID,
            expected_source_story_version=3,
        ),
    )

    assert result.valid is True


def test_coverage_matching_does_not_treat_a_different_criterion_as_covered() -> None:
    """Normalization must not make a genuinely different criterion match."""
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    content["test_scenarios"][0]["acceptance_criteria_ref"] = "the session moves"

    story = {"acceptance_criteria": ["The session moves to the selected date."]}
    result = ArtefactValidator().validate(
        ArtefactType.DESIGN,
        content,
        ValidationContext(
            source_story=story,
            expected_source_story_id=SOURCE_STORY_ID,
            expected_source_story_version=3,
        ),
    )

    assert result.valid is False
    assert any(e.code == ValidationErrorCode.ACCEPTANCE_COVERAGE for e in result.errors)


def test_duplicate_scenario_refs_still_cover_a_single_criterion() -> None:
    """Two scenarios citing the same criterion is fine — coverage only requires
    *at least one* scenario per criterion, duplicates are not an error."""
    content = valid_design()
    content["source_story_id"] = SOURCE_STORY_ID
    content["source_story_version"] = 3
    duplicate = copy.deepcopy(content["test_scenarios"][0])
    duplicate["scenario_id"] = "DS-AT-002"
    content["test_scenarios"].append(duplicate)

    story = {"acceptance_criteria": ["The session moves to the selected date."]}
    result = ArtefactValidator().validate(
        ArtefactType.DESIGN,
        content,
        ValidationContext(
            source_story=story,
            expected_source_story_id=SOURCE_STORY_ID,
            expected_source_story_version=3,
        ),
    )

    assert result.valid is True
