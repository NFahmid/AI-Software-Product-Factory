"""Reusable artefact schema/reference validation layer.

See ``gtaf_factory.orchestrator.validation.validator.ArtefactValidator`` for the
entry point every future agent should call before an artefact is
persisted, and ``schemas/`` for the canonical schemas
this layer validates against.
"""

from gtaf_factory.orchestrator.validation.reference_validator import (
    ArtefactExistenceCheck,
    validate_references,
)
from gtaf_factory.orchestrator.validation.schema_validator import validate_structure
from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)
from gtaf_factory.orchestrator.validation.validator import ArtefactValidator, ValidationContext

__all__ = [
    "ArtefactExistenceCheck",
    "ArtefactValidator",
    "ValidationContext",
    "ValidationError",
    "ValidationErrorCode",
    "ValidationResult",
    "validate_references",
    "validate_structure",
]
