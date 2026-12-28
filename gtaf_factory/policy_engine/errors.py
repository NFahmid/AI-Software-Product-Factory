"""Policy errors. Messages and details are always redacted."""

from __future__ import annotations

from typing import Any

from gtaf_factory.factory_common.redaction import default_redactor


class PolicyError(Exception):
    def __init__(self, rule_id: str, message: str, details: dict[str, Any] | None = None) -> None:
        self.rule_id = rule_id
        self.message: str = default_redactor.redact(message)
        self.details: dict[str, Any] = default_redactor.redact_obj(details or {})
        super().__init__(self.message)

    def __str__(self) -> str:
        return f"[{self.rule_id}] {self.message}"


class PolicyLoadError(PolicyError):
    """A policy file is missing, malformed or violates an invariant. The system must not start."""

    def __init__(
        self,
        message: str,
        *,
        rule_id: str = "policy.invariant",
        file: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if file is not None:
            merged["file"] = file
        self.file = file
        super().__init__(rule_id, f"{file + ': ' if file else ''}{message}", merged)


class PolicyViolationError(PolicyError):
    """An action, command, tool, credential or decision was denied by policy."""
