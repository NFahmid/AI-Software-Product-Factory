"""Tests for the artefact content schemas.

Exercises each schema directly (not through the validator) against the
fixtures in schemas/fixtures/ — the validator's own translation of
Pydantic errors into structured ValidationErrors is covered separately
in tests/test_validation.py.
"""

import pytest
from pydantic import ValidationError

from gtaf_factory.schemas.design import DesignArtefact
from gtaf_factory.schemas.fixtures import load_fixture
from gtaf_factory.schemas.product_opportunity import ProductOpportunityArtefact
from gtaf_factory.schemas.research import ResearchArtefact
from gtaf_factory.schemas.review import ReviewArtefact, ReviewArtefactV1
from gtaf_factory.schemas.user_story import UserStoryArtefact

# ---------------------------------------------------------------------------
# Research
# ---------------------------------------------------------------------------

_research = load_fixture("research")


def test_valid_research_is_accepted() -> None:
    ResearchArtefact.model_validate(_research["valid"])


def test_research_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ResearchArtefact.model_validate(_research["missing_required_field"])


def test_research_wrong_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ResearchArtefact.model_validate(_research["wrong_type"])


def test_research_invalid_enum_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ResearchArtefact.model_validate(_research["invalid_enum"])


# ---------------------------------------------------------------------------
# Product Opportunity
# ---------------------------------------------------------------------------

_opportunity = load_fixture("product_opportunity")


def test_valid_product_opportunity_is_accepted() -> None:
    ProductOpportunityArtefact.model_validate(_opportunity["valid"])


def test_product_opportunity_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ProductOpportunityArtefact.model_validate(_opportunity["missing_required_field"])


def test_product_opportunity_wrong_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ProductOpportunityArtefact.model_validate(_opportunity["wrong_type"])


def test_product_opportunity_invalid_enum_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ProductOpportunityArtefact.model_validate(_opportunity["invalid_enum"])


def test_product_opportunity_structurally_accepts_invalid_reference_fixture() -> None:
    """The 'invalid_reference' fixture is structurally well-formed.

    Existence of the referenced artefact is a referential concern
    (tests/test_validation.py), not a schema/type concern — this test
    documents that boundary explicitly.
    """
    ProductOpportunityArtefact.model_validate(_opportunity["invalid_reference"])


# ---------------------------------------------------------------------------
# User Story
# ---------------------------------------------------------------------------

_story = load_fixture("user_story")


def test_valid_user_story_is_accepted() -> None:
    UserStoryArtefact.model_validate(_story["valid"])


def test_user_story_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        UserStoryArtefact.model_validate(_story["missing_required_field"])


def test_user_story_wrong_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        UserStoryArtefact.model_validate(_story["wrong_type"])


def test_user_story_invalid_enum_is_rejected() -> None:
    with pytest.raises(ValidationError):
        UserStoryArtefact.model_validate(_story["invalid_enum"])


def test_user_story_structurally_accepts_invalid_reference_fixture() -> None:
    UserStoryArtefact.model_validate(_story["invalid_reference"])


# ---------------------------------------------------------------------------
# Design
# ---------------------------------------------------------------------------

_design = load_fixture("design")


def test_valid_design_is_accepted() -> None:
    DesignArtefact.model_validate(_design["valid"])


def test_design_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        DesignArtefact.model_validate(_design["missing_required_field"])


def test_design_wrong_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        DesignArtefact.model_validate(_design["wrong_type"])


def test_design_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        DesignArtefact.model_validate(_design["unknown_field"])


def test_design_structurally_accepts_invalid_reference_fixture() -> None:
    DesignArtefact.model_validate(_design["invalid_reference"])


# The 12 mandated Design sections, mapped to their schema field names.
_DESIGN_SECTION_FIELDS = [
    "feature_overview",
    "user_journey",
    "components",
    "states",
    "interactions",
    "error_handling",
    "empty_states",
    "loading_states",
    "accessibility_requirements",
    "edge_cases",
    "technical_constraints",
    "test_scenarios",
]

# The 11 sections whose value is a list (feature_overview is the one string).
_DESIGN_LIST_SECTION_FIELDS = [
    field for field in _DESIGN_SECTION_FIELDS if field != "feature_overview"
]


def test_design_omitted_section_is_rejected_and_named():
    for field in _DESIGN_SECTION_FIELDS:
        content = dict(_design["valid"])
        del content[field]

        with pytest.raises(ValidationError) as excinfo:
            DesignArtefact.model_validate(content)

        assert any(error["loc"][0] == field for error in excinfo.value.errors())


def test_design_empty_list_section_is_rejected_and_named():
    for field in _DESIGN_LIST_SECTION_FIELDS:
        content = dict(_design["valid"])
        content[field] = []

        with pytest.raises(ValidationError) as excinfo:
            DesignArtefact.model_validate(content)

        assert any(error["loc"][0] == field for error in excinfo.value.errors())


def test_design_whitespace_only_list_entry_is_rejected():
    for field in [
        f for f in _DESIGN_LIST_SECTION_FIELDS if f not in ("components", "test_scenarios")
    ]:
        content = dict(_design["valid"])
        content[field] = ["   "]

        with pytest.raises(ValidationError) as excinfo:
            DesignArtefact.model_validate(content)

        assert any(error["loc"][0] == field for error in excinfo.value.errors())


def test_design_feature_overview_empty_string_is_rejected() -> None:
    content = dict(_design["valid"])
    content["feature_overview"] = ""

    with pytest.raises(ValidationError) as excinfo:
        DesignArtefact.model_validate(content)

    assert any(error["loc"][0] == "feature_overview" for error in excinfo.value.errors())


def test_design_not_applicable_entry_is_accepted():
    for field in [
        "error_handling",
        "empty_states",
        "loading_states",
        "accessibility_requirements",
        "technical_constraints",
    ]:
        content = dict(_design["valid"])
        content[field] = ["Not applicable: no such state for this feature."]

        DesignArtefact.model_validate(content)


# ---------------------------------------------------------------------------
# Review (the frozen review/1 schema; review/2 is covered by tests/review/test_schema.py)
# ---------------------------------------------------------------------------

_review = load_fixture("review")


def test_valid_review_is_accepted() -> None:
    ReviewArtefactV1.model_validate(_review["valid"])


def test_review_missing_required_field_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ReviewArtefactV1.model_validate(_review["missing_required_field"])


def test_review_wrong_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ReviewArtefactV1.model_validate(_review["wrong_type"])


def test_review_invalid_enum_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ReviewArtefactV1.model_validate(_review["invalid_enum"])


def test_review_structurally_accepts_invalid_reference_fixture() -> None:
    ReviewArtefactV1.model_validate(_review["invalid_reference"])


# ---------------------------------------------------------------------------
# JSON Schema export (interop / no-competing-source-of-truth check)
# ---------------------------------------------------------------------------


def test_schema_exports_valid_json_schema():
    for schema_cls in [
        ResearchArtefact,
        ProductOpportunityArtefact,
        UserStoryArtefact,
        DesignArtefact,
        ReviewArtefact,
        ReviewArtefactV1,
    ]:
        import jsonschema

        json_schema = schema_cls.model_json_schema()
        jsonschema.Draft202012Validator.check_schema(json_schema)
