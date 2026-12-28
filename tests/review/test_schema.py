"""The strict ``review/2`` schema, its JSON Schema files, and compatibility with ``review/1``."""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from pydantic import BaseModel, ValidationError

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.validation import ArtefactValidator
from gtaf_factory.prompts.reviewer.v2 import EXAMPLE_OUTPUT
from gtaf_factory.schemas import REFERENCE_FIELDS, resolve_schema
from gtaf_factory.schemas.fixtures import load_fixture
from gtaf_factory.schemas.review import (
    PROVENANCE_FIELDS,
    ReviewArtefact,
    ReviewArtefactV1,
    ReviewFindings,
    review_model_for,
)
from gtaf_factory.schemas.review_export import SCHEMA_DIR, build_schemas
from tests.review.support import changes_required_findings, concern, findings, gap, issue

ROOT = Path(__file__).resolve().parents[2]


def artefact(**overrides: Any) -> dict[str, Any]:
    """A complete, valid review/2 content (model part plus the orchestration layer's part)."""
    body = findings("passed")
    body.update(
        schema_version="review/2",
        review_id="REV-001",
        workflow_id=str(uuid.uuid4()),
        iteration=1,
        source_story_id=str(uuid.uuid4()),
        source_story_version=1,
        source_design_id=str(uuid.uuid4()),
        source_design_version=1,
        source_engineering_run_id=str(uuid.uuid4()),
        source_engineering_run_version=1,
        source_ci_result_id=str(uuid.uuid4()),
        source_ci_result_version=1,
        independence={
            "policy": "require_different",
            "reviewer_provider": "openrouter",
            "reviewer_model": "deepseek/reviewer",
            "engineering_provider": "openrouter",
            "engineering_model": "deepseek/engineer",
            "same_provider": True,
            "same_model": False,
        },
    )
    body.update(overrides)
    return body


def rejected(content: dict[str, Any], model: type[BaseModel] = ReviewArtefact) -> ValidationError:
    with pytest.raises(ValidationError) as raised:
        model.model_validate(content)
    return raised.value


def paths(error: ValidationError) -> set[str]:
    return {".".join(str(p) for p in e["loc"]) for e in error.errors()}


# ----- valid --------------------------------------------------------------------------------------


def test_a_valid_review_passes() -> None:
    ReviewArtefact.model_validate(artefact())
    ReviewArtefact.model_validate(artefact(**changes_required_findings()))


def test_a_review_with_every_kind_of_finding_passes() -> None:
    full = artefact(
        **changes_required_findings(
            non_blocking_issues=[issue("N1", category="maintainability", severity="low")],
            test_gaps=[gap("T1"), gap("T2", criterion_id=None, blocking=False)],
            security_concerns=[concern("S1", location=None)],
        )
    )

    parsed = ReviewArtefact.model_validate(full)

    assert parsed.test_gaps[1].criterion_id is None and parsed.security_concerns[0].location is None


def test_the_example_in_the_prompt_is_a_valid_answer() -> None:
    ReviewFindings.model_validate(EXAMPLE_OUTPUT)
    # and an answer is exactly the review minus what the orchestration layer adds
    assert set(ReviewFindings.model_fields) == set(ReviewArtefact.model_fields) - PROVENANCE_FIELDS


# ----- mandatory fields, unknown properties, enums, bounds ----------------------------------------


def test_every_field_of_the_stored_review_is_mandatory():
    for field in sorted(ReviewArtefact.model_fields):
        content = artefact()
        del content[field]

        assert field in paths(rejected(content))


def test_every_field_the_model_writes_is_mandatory():
    for field in [
        "decision",
        "criteria_results",
        "blocking_issues",
        "non_blocking_issues",
        "test_gaps",
    ] + ["security_concerns", "summary"]:
        content = findings()
        del content[field]

        assert field in paths(rejected(content, ReviewFindings))


def test_unknown_properties_are_rejected_everywhere() -> None:
    top = artefact(confidence=0.9)
    nested_issue = artefact(**changes_required_findings(blocking_issues=[issue("B1", extra="x")]))
    nested_criterion = artefact()
    nested_criterion["criteria_results"][0]["note"] = "x"
    nested_independence = artefact()
    nested_independence["independence"]["cost"] = 1

    assert paths(rejected(top)) == {"confidence"}
    assert paths(rejected(nested_issue)) == {"blocking_issues.0.extra"}
    assert paths(rejected(nested_criterion)) == {"criteria_results.0.note"}
    assert paths(rejected(nested_independence)) == {"independence.cost"}


@pytest.mark.parametrize(
    ("mutate", "where"),
    [
        (lambda c: c.update(decision="looks_good_to_me"), "decision"),
        (lambda c: c.update(decision="Passed"), "decision"),
        (lambda c: c["criteria_results"][0].update(verdict="mostly"), "criteria_results.0.verdict"),
        (
            lambda c: c.update(blocking_issues=[issue(category="style")]),
            "blocking_issues.0.category",
        ),
        (
            lambda c: c.update(blocking_issues=[issue(severity="critical")]),
            "blocking_issues.0.severity",
        ),
        (lambda c: c["independence"].update(policy="whatever"), "independence.policy"),
        (lambda c: c.update(schema_version="review/3"), "schema_version"),
    ],
)
def test_every_categorical_field_is_an_enum(mutate, where: str) -> None:
    content = artefact()
    mutate(content)

    assert where in paths(rejected(content))


@pytest.mark.parametrize(
    ("mutate", "where"),
    [
        (lambda c: c.update(summary="x" * 1501), "summary"),
        (lambda c: c.update(summary=""), "summary"),
        (
            lambda c: c["criteria_results"][0].update(evidence="x" * 301),
            "criteria_results.0.evidence",
        ),
        (lambda c: c["criteria_results"][0].update(evidence="no"), "criteria_results.0.evidence"),
        (
            lambda c: c["criteria_results"][0].update(evidence_refs=["a.py"] * 6),
            "criteria_results.0.evidence_refs",
        ),
        (
            lambda c: c["criteria_results"][0].update(evidence_refs=["x" * 201]),
            "criteria_results.0.evidence_refs.0",
        ),
        (lambda c: c.update(criteria_results=[]), "criteria_results"),
        (
            lambda c: c.update(criteria_results=[findings()["criteria_results"][0]] * 31),
            "criteria_results",
        ),
        (
            lambda c: c.update(blocking_issues=[issue(f"B{n}") for n in range(1, 22)]),
            "blocking_issues",
        ),
        (
            lambda c: c.update(blocking_issues=[issue(description="x" * 601)]),
            "blocking_issues.0.description",
        ),
        (
            lambda c: c.update(blocking_issues=[issue(description="short")]),
            "blocking_issues.0.description",
        ),
        (
            lambda c: c.update(blocking_issues=[issue(suggested_fix="x" * 401)]),
            "blocking_issues.0.suggested_fix",
        ),
        (
            lambda c: c.update(blocking_issues=[issue(location="x" * 201)]),
            "blocking_issues.0.location",
        ),
        (
            lambda c: c.update(test_gaps=[gap(suggested_test="x" * 301)]),
            "test_gaps.0.suggested_test",
        ),
        (
            lambda c: c.update(security_concerns=[concern(description="x" * 401)]),
            "security_concerns.0.description",
        ),
        (lambda c: c.update(iteration=0), "iteration"),
        (lambda c: c.update(review_id="REV-1"), "review_id"),
        (lambda c: c.update(workflow_id="not-a-uuid"), "workflow_id"),
        (lambda c: c.update(source_ci_result_id="nope"), "source_ci_result_id"),
        (lambda c: c.update(source_story_version=0), "source_story_version"),
    ],
)
def test_strings_arrays_and_numbers_are_bounded(mutate, where: str) -> None:
    content = artefact()
    mutate(content)

    assert where in paths(rejected(content))


def test_malformed_issue_entries_are_rejected():
    for bad_entry, where in [
        ("a string instead of an issue", "blocking_issues.0"),
        ({"id": "B1"}, "blocking_issues.0.category"),
        (issue("bug"), "blocking_issues.0.id"),
        (issue("B1", suggested_fix=None), "blocking_issues.0.suggested_fix"),
        (issue("B1", description=None), "blocking_issues.0.description"),
        (issue("B1", location=["app.py"]), "blocking_issues.0.location"),
    ]:
        content = artefact(blocking_issues=[bad_entry])

        assert where in paths(rejected(content))


def test_malformed_test_gaps_are_rejected():
    for bad, where in [
        (gap("T1", blocking="yes"), "test_gaps.0.blocking"),
        (gap("T1", criterion_id="criterion 1"), "test_gaps.0.criterion_id"),
        (gap("T1", behaviour="x"), "test_gaps.0.behaviour"),
        (
            {k: v for k, v in gap("T1").items() if k != "suggested_test"},
            "test_gaps.0.suggested_test",
        ),
    ]:
        assert where in paths(rejected(artefact(test_gaps=[bad])))


def test_a_security_concern_must_say_whether_it_blocks_and_how_to_fix_it() -> None:
    without_blocking = {k: v for k, v in concern("S1").items() if k != "blocking"}
    without_fix = {k: v for k, v in concern("S1").items() if k != "suggested_fix"}

    assert "security_concerns.0.blocking" in paths(
        rejected(artefact(security_concerns=[without_blocking]))
    )
    assert "security_concerns.0.suggested_fix" in paths(
        rejected(artefact(security_concerns=[without_fix]))
    )


# ----- the JSON Schema files ----------------------------------------------------------------------


def test_the_checked_in_json_schema_files_are_generated_from_the_models() -> None:
    for name, expected in build_schemas().items():
        checked_in = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
        assert checked_in == expected, (
            f"run: python -m gtaf_factory.schemas.review_export ({name} drifted)"
        )


def _objects(node: Any):
    if isinstance(node, dict):
        if node.get("type") == "object" and "properties" in node:
            yield node
        for value in node.values():
            yield from _objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from _objects(value)


@pytest.mark.parametrize("name", ["review.schema.json", "review.v1.schema.json"])
def test_the_json_schemas_close_every_object(name: str) -> None:
    schema = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))

    jsonschema.Draft202012Validator.check_schema(schema)
    objects = list(_objects(schema))
    assert objects and all(o.get("additionalProperties") is False for o in objects)
    assert all(o.get("required") for o in objects)


def test_the_json_schema_accepts_a_valid_review_and_rejects_a_loose_one() -> None:
    schema = json.loads((SCHEMA_DIR / "review.schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)

    assert not list(validator.iter_errors(artefact()))
    assert list(validator.iter_errors(artefact(extra=1)))
    assert list(validator.iter_errors(artefact(decision="maybe")))
    assert list(validator.iter_errors(artefact(blocking_issues=["a free-text issue"])))


def test_the_schema_stays_compact() -> None:
    """Every field costs tokens on every review (NFR-07): the model writes 7 keys, no more."""
    assert len(ReviewFindings.model_fields) == 7
    assert len(ReviewArtefact.model_fields) - len(ReviewFindings.model_fields) == 13


# ----- versions: review/1 stays valid and is never rewritten --------------------------------------


def v1_content() -> dict[str, Any]:
    return copy.deepcopy(load_fixture("review")["valid"])


def test_a_review_without_a_schema_version_is_a_v1_review() -> None:
    assert review_model_for(v1_content()) is ReviewArtefactV1
    assert review_model_for(artefact()) is ReviewArtefact
    assert resolve_schema(ArtefactType.REVIEW_REPORT, v1_content()) is ReviewArtefactV1
    assert resolve_schema(ArtefactType.REVIEW_REPORT, artefact()) is ReviewArtefact
    # a type with one schema resolves to it, whatever the content
    assert resolve_schema(ArtefactType.DESIGN, {}).__name__ == "DesignArtefact"


def test_a_stored_day_1_review_still_validates_under_its_original_version() -> None:
    validator = ArtefactValidator()

    assert validator.validate(ArtefactType.REVIEW_REPORT, v1_content()).valid
    assert validator.validate(ArtefactType.REVIEW_REPORT, artefact()).valid


def test_v1_does_not_pass_as_v2_and_v2_does_not_pass_as_v1() -> None:
    validator = ArtefactValidator()
    v1_claiming_v2 = {**v1_content(), "schema_version": "review/2"}
    v2_without_version = {k: v for k, v in artefact().items() if k != "schema_version"}

    assert not validator.validate(ArtefactType.REVIEW_REPORT, v1_claiming_v2).valid
    assert not validator.validate(ArtefactType.REVIEW_REPORT, v2_without_version).valid


def test_the_v1_schema_is_frozen() -> None:
    expected = {
        "review_id",
        "decision",
        "blocking_issues",
        "non_blocking_issues",
        "test_gaps",
        "security_concerns",
        "summary",
        "source_engineering_run_id",
    }

    assert set(ReviewArtefactV1.model_fields) == expected
    ReviewArtefactV1.model_validate(v1_content())


def test_review_references_are_checked_for_both_versions() -> None:
    fields = REFERENCE_FIELDS[ArtefactType.REVIEW_REPORT]

    assert "source_engineering_run_id" in fields  # v1 and v2
    assert {"source_story_id", "source_design_id", "source_ci_result_id"} <= set(fields)
