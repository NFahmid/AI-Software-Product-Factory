"""Tests for the reusable validation layer.

Structural-only cases use an in-memory payload and no repository.
Reference-validation cases run against the real PostgreSQL database
through ``ArtefactService`` (same fixture pattern as
tests/test_artefact_service.py), demonstrating that reference checking
works through the repository abstraction rather than any direct
database coupling inside the schema/validator modules themselves.
"""

import uuid
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.validation import (
    ArtefactValidator,
    ValidationContext,
    ValidationErrorCode,
    validate_structure,
)
from gtaf_factory.schemas.fixtures import load_fixture


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


@pytest.fixture()
def artefacts(db: Session) -> ArtefactService:
    return ArtefactService(db)


@pytest.fixture()
def validator() -> ArtefactValidator:
    return ArtefactValidator()


def make_workflow(db: Session, **overrides) -> Workflow:
    defaults = {"name": "Validation test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    return workflow


# ---------------------------------------------------------------------------
# Structural validation — success
# ---------------------------------------------------------------------------


def test_valid_payload_returns_success(validator: ArtefactValidator) -> None:
    payload = load_fixture("research")["valid"]
    result = validator.validate(ArtefactType.RESEARCH, payload)
    assert result.valid is True
    assert result.errors == []


def test_valid_payload_as_json_string_returns_success(validator: ArtefactValidator) -> None:
    import json

    payload = load_fixture("research")["valid"]
    result = validator.validate(ArtefactType.RESEARCH, json.dumps(payload))
    assert result.valid is True


# ---------------------------------------------------------------------------
# Structural validation — failures
# ---------------------------------------------------------------------------


def test_malformed_json_returns_structured_error(validator: ArtefactValidator) -> None:
    result = validator.validate(ArtefactType.RESEARCH, "{not valid json")
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.MALFORMED_JSON


def test_missing_field_returns_structured_error(validator: ArtefactValidator) -> None:
    payload = load_fixture("user_story")["missing_required_field"]
    result = validator.validate(ArtefactType.USER_STORY, payload)
    assert result.valid is False
    assert any(e.code == ValidationErrorCode.REQUIRED for e in result.errors)


def test_wrong_type_returns_structured_error(validator: ArtefactValidator) -> None:
    payload = load_fixture("user_story")["wrong_type"]
    result = validator.validate(ArtefactType.USER_STORY, payload)
    assert result.valid is False
    assert any(e.code == ValidationErrorCode.INVALID_TYPE for e in result.errors)


def test_invalid_enum_returns_structured_error(validator: ArtefactValidator) -> None:
    payload = load_fixture("user_story")["invalid_enum"]
    result = validator.validate(ArtefactType.USER_STORY, payload)
    assert result.valid is False
    error = next(e for e in result.errors if e.path == "priority")
    assert error.code == ValidationErrorCode.INVALID_ENUM


def test_nested_validation_error_identifies_correct_path(validator: ArtefactValidator) -> None:
    payload = dict(
        load_fixture("design")["valid"],
        components=[{"name": "ScheduleScreen", "description": "ok"}, {"name": 123}],
    )
    result = validator.validate(ArtefactType.DESIGN, payload)
    assert result.valid is False
    assert any(e.path == "components[1].name" for e in result.errors)


def test_multiple_validation_errors_are_returned_together(validator: ArtefactValidator) -> None:
    payload = {"story_id": "US-999"}
    result = validator.validate(ArtefactType.USER_STORY, payload)
    assert result.valid is False
    assert len(result.errors) > 1


def test_unknown_artefact_type_is_reported(validator: ArtefactValidator) -> None:
    result = validator.validate(ArtefactType.EPIC, {})
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.UNKNOWN_ARTEFACT_TYPE


def test_non_object_json_payload_is_rejected(validator: ArtefactValidator) -> None:
    result = validator.validate(ArtefactType.RESEARCH, "[1, 2, 3]")
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.INVALID_TYPE


def test_oversized_payload_is_rejected(validator: ArtefactValidator) -> None:
    huge_payload = "x" * 1_000_001
    result = validator.validate(ArtefactType.RESEARCH, huge_payload)
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.PAYLOAD_TOO_LARGE


def test_deeply_nested_payload_is_rejected(validator: ArtefactValidator) -> None:
    nested: dict = {"x": 1}
    for _ in range(30):
        nested = {"x": nested}
    result = validator.validate(ArtefactType.RESEARCH, nested)
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.PAYLOAD_TOO_LARGE


def test_unknown_field_is_rejected(validator: ArtefactValidator) -> None:
    payload = dict(load_fixture("research")["valid"], unexpected_field="nope")
    result = validator.validate(ArtefactType.RESEARCH, payload)
    assert result.valid is False
    assert any(e.code == ValidationErrorCode.UNKNOWN_FIELD for e in result.errors)


# ---------------------------------------------------------------------------
# Reference validation
# ---------------------------------------------------------------------------


def test_reference_validation_is_skipped_without_a_repository(
    validator: ArtefactValidator,
) -> None:
    """No repository in context -> structural-only validation, not a failure."""
    payload = load_fixture("user_story")["invalid_reference"]
    result = validator.validate(ArtefactType.USER_STORY, payload)
    assert result.valid is True


def test_valid_artefact_reference_is_accepted(
    db: Session, artefacts: ArtefactService, validator: ArtefactValidator
) -> None:
    workflow = make_workflow(db)
    opportunity = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={"x": 1},
        produced_by="pm-agent",
    )

    payload = dict(
        load_fixture("user_story")["valid"],
        source_opportunity_ids=[str(opportunity.artefact_id)],
        source_research_ids=[],
    )
    result = validator.validate(
        ArtefactType.USER_STORY, payload, ValidationContext(artefact_repository=artefacts)
    )
    assert result.valid is True


def test_invalid_artefact_reference_is_detected(
    db: Session, artefacts: ArtefactService, validator: ArtefactValidator
) -> None:
    workflow = make_workflow(db)
    payload = dict(
        load_fixture("user_story")["valid"],
        source_opportunity_ids=[str(uuid.uuid4())],
    )
    result = validator.validate(
        ArtefactType.USER_STORY, payload, ValidationContext(artefact_repository=artefacts)
    )
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.INVALID_REFERENCE
    assert result.errors[0].path == "source_opportunity_ids[0]"
    # workflow created only to mirror realistic usage; not asserted on directly
    assert workflow.workflow_id is not None


def test_malformed_artefact_reference_is_detected(
    artefacts: ArtefactService, validator: ArtefactValidator
) -> None:
    payload = dict(
        load_fixture("user_story")["valid"],
        source_opportunity_ids=["not-a-uuid"],
    )
    result = validator.validate(
        ArtefactType.USER_STORY, payload, ValidationContext(artefact_repository=artefacts)
    )
    assert result.valid is False
    assert result.errors[0].code == ValidationErrorCode.INVALID_REFERENCE


def test_reference_checking_uses_repository_abstraction_not_database_coupling(
    validator: ArtefactValidator,
) -> None:
    """A hand-written fake repository (no SQLAlchemy/Postgres at all) works.

    Demonstrates that orchestrator.validation depends only on the
    ArtefactExistenceCheck protocol, not on ArtefactService or any
    database-specific type.
    """

    class FakeRepository:
        def __init__(self, known_ids: set[uuid.UUID]) -> None:
            self._known_ids = known_ids

        def get_latest_version(self, artefact_id: uuid.UUID) -> object:
            if artefact_id not in self._known_ids:
                raise LookupError("not found")
            return object()

    known_id = uuid.uuid4()
    repo = FakeRepository({known_id})

    payload = dict(
        load_fixture("user_story")["valid"],
        source_opportunity_ids=[str(known_id)],
        source_research_ids=[],
    )
    result = validator.validate(
        ArtefactType.USER_STORY, payload, ValidationContext(artefact_repository=repo)
    )
    assert result.valid is True


def test_reference_validation_does_not_run_when_structural_validation_fails(
    artefacts: ArtefactService, validator: ArtefactValidator
) -> None:
    """A structurally invalid payload short-circuits before any reference lookup."""
    payload = {"story_id": "US-999"}
    result = validator.validate(
        ArtefactType.USER_STORY, payload, ValidationContext(artefact_repository=artefacts)
    )
    assert result.valid is False
    assert all(e.code != ValidationErrorCode.INVALID_REFERENCE for e in result.errors)


# ---------------------------------------------------------------------------
# validate_structure() returns usable validated content
# ---------------------------------------------------------------------------


def test_validate_structure_returns_validated_content_on_success() -> None:
    payload = load_fixture("research")["valid"]
    result, content = validate_structure(ArtefactType.RESEARCH, payload)
    assert result.valid is True
    assert content is not None
    assert content["research_id"] == "R-001"


def test_validate_structure_returns_none_content_on_failure() -> None:
    result, content = validate_structure(ArtefactType.RESEARCH, {})
    assert result.valid is False
    assert content is None
