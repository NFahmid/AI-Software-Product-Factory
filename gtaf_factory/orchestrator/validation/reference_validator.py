"""Referential validation: do the artefact IDs a payload cites actually exist?

Deliberately separate from ``schema_validator.py`` (structural checks)
per the task brief: "Separate structural validation from referential
validation." This module never queries the database directly — it
depends only on ``ArtefactExistenceCheck``, a small ``Protocol`` any
repository can satisfy, so the validation layer stays decoupled from
PostgreSQL/SQLAlchemy specifics (docs/architecture.md §1.3: schema/
validation code must not become a second place that knows how
artefacts are persisted).

``gtaf_factory.orchestrator.artefacts.ArtefactService`` satisfies this protocol
structurally today (``get_latest_version(artefact_id) -> Artefact``,
raising ``ArtefactNotFoundError`` when missing) with no changes needed
on that class.
"""

import uuid
from typing import Any, Protocol

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)
from gtaf_factory.schemas import REFERENCE_FIELDS


class ArtefactExistenceCheck(Protocol):
    """The minimum a repository must support for reference validation.

    Satisfied structurally by ``gtaf_factory.orchestrator.artefacts.ArtefactService``
    (its ``get_latest_version`` already raises a not-found error) —
    intentionally not importing that class here, so a caller can supply
    any repository/test double without this module depending on it.
    """

    def get_latest_version(self, artefact_id: uuid.UUID) -> Any:
        """Return the latest version of the artefact lineage, or raise if not found."""
        ...


def validate_references(
    artefact_type: ArtefactType,
    content: dict[str, Any],
    artefact_repository: ArtefactExistenceCheck | None,
) -> ValidationResult:
    """Check that every artefact-reference field in ``content`` resolves to a real artefact.

    ``content`` is assumed to have already passed structural validation
    (``schema_validator.validate_structure``) — this function trusts
    that reference fields are well-formed strings/lists of strings and
    only checks *existence*. When ``artefact_repository`` is ``None``,
    reference validation is skipped entirely (structural-only mode,
    e.g. for a caller with no database access) and this returns
    ``ValidationResult.ok()`` — it never fails a check it cannot
    perform, only reports the checks it *does* perform.
    """
    reference_fields = REFERENCE_FIELDS.get(artefact_type, ())
    if not reference_fields or artefact_repository is None:
        return ValidationResult.ok()

    errors: list[ValidationError] = []
    for field_name in reference_fields:
        raw_value = content.get(field_name)
        if raw_value is None:
            continue
        ids = raw_value if isinstance(raw_value, list) else [raw_value]
        for index, id_value in enumerate(ids):
            path = f"{field_name}[{index}]" if isinstance(raw_value, list) else field_name
            error = _check_reference(id_value, path, artefact_repository)
            if error is not None:
                errors.append(error)

    if errors:
        return ValidationResult.failed(errors)
    return ValidationResult.ok()


def _check_reference(
    id_value: Any, path: str, artefact_repository: ArtefactExistenceCheck
) -> ValidationError | None:
    try:
        artefact_uuid = uuid.UUID(str(id_value))
    except (ValueError, AttributeError, TypeError):
        return ValidationError(
            path=path,
            code=ValidationErrorCode.INVALID_REFERENCE,
            message=f"'{id_value}' is not a valid artefact reference ID (expected a UUID).",
        )

    try:
        artefact_repository.get_latest_version(artefact_uuid)
    except Exception:
        # Any repository lookup failure (not-found, or any other error
        # surfaced by the repository) means the reference cannot be
        # confirmed to exist. The repository's own exception type is
        # intentionally not imported/caught by name here, keeping this
        # module decoupled from a specific repository implementation.
        return ValidationError(
            path=path,
            code=ValidationErrorCode.INVALID_REFERENCE,
            message=f"Referenced artefact '{id_value}' does not exist.",
        )
    return None
