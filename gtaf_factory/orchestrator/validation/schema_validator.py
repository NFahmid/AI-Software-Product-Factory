"""Structural validation: malformed JSON, required fields, types, enums, nesting.

Delegates the actual checking to the Pydantic model registered in
``schemas.ARTEFACT_SCHEMAS`` (the canonical schema layer) and translates
Pydantic's own ``ValidationError`` into this project's structured
``ValidationError`` shape. This module never touches the database or
any repository — see ``reference_validator.py`` for referential checks,
kept separate per "Separate structural validation from referential
validation" in the task brief.
"""

import json
from typing import Any

from pydantic import ValidationError as PydanticValidationError

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)
from gtaf_factory.schemas import ARTEFACT_SCHEMAS, resolve_schema
from gtaf_factory.schemas.base import ArtefactContentModel

# Untrusted LLM output could pathologically nest JSON to exhaust the
# stack/CPU during parsing or Pydantic validation (SRS security review:
# "denial-of-service risks from pathological payloads"). Well above any
# artefact schema's real nesting depth (deepest today is Design's
# components/test_scenarios, depth 2).
_MAX_JSON_NESTING_DEPTH = 20

# Guards against an agent (or a prompt-injected tool) returning a
# multi-megabyte payload for what should be a few KB of structured
# text; validated before parsing so a huge string never even reaches
# json.loads.
_MAX_PAYLOAD_BYTES = 1_000_000

_PYDANTIC_ERROR_CODE_MAP: dict[str, ValidationErrorCode] = {
    "missing": ValidationErrorCode.REQUIRED,
    "enum": ValidationErrorCode.INVALID_ENUM,
    "extra_forbidden": ValidationErrorCode.UNKNOWN_FIELD,
}


def _pydantic_loc_to_path(loc: tuple[int | str, ...]) -> str:
    """Render a Pydantic error ``loc`` tuple as a dotted/bracketed path.

    E.g. ``("components", 1, "name")`` -> ``"components[1].name"``.
    """
    if not loc:
        return "<root>"
    parts: list[str] = [str(loc[0])]
    for segment in loc[1:]:
        if isinstance(segment, int):
            parts.append(f"[{segment}]")
        else:
            parts.append(f".{segment}")
    return "".join(parts)


def _map_error_code(pydantic_error_type: str) -> ValidationErrorCode:
    if pydantic_error_type in _PYDANTIC_ERROR_CODE_MAP:
        return _PYDANTIC_ERROR_CODE_MAP[pydantic_error_type]
    if pydantic_error_type.endswith("_type") or pydantic_error_type.startswith(
        ("int_", "string_", "float_", "bool_", "list_", "dict_")
    ):
        return ValidationErrorCode.INVALID_TYPE
    return ValidationErrorCode.INVALID_VALUE


def _json_nesting_depth(value: Any, current_depth: int = 0) -> int:
    if current_depth > _MAX_JSON_NESTING_DEPTH:
        return current_depth
    if isinstance(value, dict):
        if not value:
            return current_depth
        return max(_json_nesting_depth(v, current_depth + 1) for v in value.values())
    if isinstance(value, list):
        if not value:
            return current_depth
        return max(_json_nesting_depth(v, current_depth + 1) for v in value)
    return current_depth


def validate_structure(
    artefact_type: ArtefactType, payload: str | bytes | dict[str, Any]
) -> tuple[ValidationResult, dict[str, Any] | None]:
    """Structurally validate ``payload`` against the schema for ``artefact_type``.

    ``payload`` may be a raw JSON string/bytes (as an agent would
    return it) or an already-parsed dict. Returns the structural
    ``ValidationResult`` alongside the parsed-and-validated content
    dict on success (``None`` on failure), so a caller doesn't have to
    re-parse/re-validate to get the usable payload.
    """
    schema_cls = ARTEFACT_SCHEMAS.get(artefact_type)
    if schema_cls is None:
        return (
            ValidationResult.failed(
                [
                    ValidationError(
                        path="<root>",
                        code=ValidationErrorCode.UNKNOWN_ARTEFACT_TYPE,
                        message=f"No schema is registered for artefact type '{artefact_type}'.",
                    )
                ]
            ),
            None,
        )

    parse_result = _parse_payload(payload)
    if isinstance(parse_result, ValidationResult):
        return parse_result, None
    parsed = parse_result

    depth = _json_nesting_depth(parsed)
    if depth > _MAX_JSON_NESTING_DEPTH:
        return (
            ValidationResult.failed(
                [
                    ValidationError(
                        path="<root>",
                        code=ValidationErrorCode.PAYLOAD_TOO_LARGE,
                        message=(
                            f"Payload nesting depth ({depth}) exceeds the maximum "
                            f"allowed depth ({_MAX_JSON_NESTING_DEPTH})."
                        ),
                    )
                ]
            ),
            None,
        )

    # Versioned types (REVIEW_REPORT) validate against the schema the content was written under.
    return _validate_with_schema(resolve_schema(artefact_type, parsed), parsed)


def _parse_payload(payload: str | bytes | dict[str, Any]) -> dict[str, Any] | ValidationResult:
    """Return the parsed payload dict, or a failed ``ValidationResult`` explaining why not."""
    if isinstance(payload, dict):
        return payload

    raw_bytes = payload.encode("utf-8") if isinstance(payload, str) else payload
    if len(raw_bytes) > _MAX_PAYLOAD_BYTES:
        return ValidationResult.failed(
            [
                ValidationError(
                    path="<root>",
                    code=ValidationErrorCode.PAYLOAD_TOO_LARGE,
                    message=(
                        f"Payload size ({len(raw_bytes)} bytes) exceeds the maximum "
                        f"allowed size ({_MAX_PAYLOAD_BYTES} bytes)."
                    ),
                )
            ]
        )

    try:
        parsed = json.loads(raw_bytes)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return ValidationResult.failed(
            [
                ValidationError(
                    path="<root>",
                    code=ValidationErrorCode.MALFORMED_JSON,
                    message=f"Payload is not valid JSON: {exc}",
                )
            ]
        )

    if not isinstance(parsed, dict):
        return ValidationResult.failed(
            [
                ValidationError(
                    path="<root>",
                    code=ValidationErrorCode.INVALID_TYPE,
                    message="Payload must be a JSON object.",
                )
            ]
        )
    return parsed


def _validate_with_schema(
    schema_cls: type[ArtefactContentModel], parsed: dict[str, Any]
) -> tuple[ValidationResult, dict[str, Any] | None]:
    try:
        instance = schema_cls.model_validate(parsed)
    except PydanticValidationError as exc:
        errors = [
            ValidationError(
                path=_pydantic_loc_to_path(err["loc"]),
                code=_map_error_code(err["type"]),
                message=err["msg"],
            )
            for err in exc.errors()
        ]
        return ValidationResult.failed(errors), None

    return ValidationResult.ok(), instance.model_dump(mode="json")
