"""Structured validation result/error types.

Deliberately plain dataclasses, not exceptions: validation failure is
an expected, common outcome (an LLM-generated artefact failing schema
checks) that the caller must inspect and act on — not an exceptional
control-flow event to catch, per "the validation layer should NOT
itself become an LLM correction agent" in the task brief. Callers
(e.g. a future PM Agent's retry loop) branch on ``ValidationResult.valid``.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ValidationErrorCode(StrEnum):
    """Machine-readable category for a single validation failure.

    Kept small and stable so a calling agent/orchestrator can branch on
    ``code`` (e.g. "malformed_json never gets prompted for a retry with
    the same payload") without parsing ``message`` text.
    """

    MALFORMED_JSON = "malformed_json"
    REQUIRED = "required"
    INVALID_TYPE = "invalid_type"
    INVALID_ENUM = "invalid_enum"
    INVALID_VALUE = "invalid_value"
    UNKNOWN_FIELD = "unknown_field"
    UNKNOWN_ARTEFACT_TYPE = "unknown_artefact_type"
    INVALID_REFERENCE = "invalid_reference"
    INCONSISTENT_REFERENCE = "inconsistent_reference"
    ACCEPTANCE_COVERAGE = "acceptance_coverage"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    UI_INCONSISTENT = "ui_inconsistent"


@dataclass(frozen=True, slots=True)
class ValidationError:
    """One actionable validation failure.

    ``path`` uses dot/bracket notation matching the offending field,
    e.g. ``"acceptance_criteria"`` or ``"components[1].name"``, so a
    caller (human or agent) can locate exactly what to fix without
    re-deriving structure from a vague message.
    """

    path: str
    code: ValidationErrorCode
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "code": str(self.code), "message": self.message}


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Outcome of validating one artefact payload.

    ``valid`` is true only when both structural and (if requested)
    referential validation pass. ``errors`` accumulates every failure
    found in one pass rather than stopping at the first, so a caller
    (or an LLM correction step) can fix everything in one retry instead
    of discovering issues one at a time.
    """

    valid: bool
    errors: list[ValidationError] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"valid": self.valid, "errors": [e.to_dict() for e in self.errors]}

    @classmethod
    def ok(cls) -> "ValidationResult":
        return cls(valid=True, errors=[])

    @classmethod
    def failed(cls, errors: list[ValidationError]) -> "ValidationResult":
        return cls(valid=False, errors=errors)
