"""Validation-engine errors."""

from __future__ import annotations


class ValidationConfigError(Exception):
    """A check configuration is missing, unreadable or invalid. There is no fallback config.

    ``problems`` lists every issue found (location and reason), so one run of the
    loader shows everything that needs fixing.
    """

    def __init__(self, message: str, problems: list[str] | None = None) -> None:
        self.problems: list[str] = list(problems or [])
        super().__init__(message)


class AmbiguousValidationConfigError(ValidationConfigError):
    """Both ``<project>.yaml`` and ``<project>.yml`` exist: which one counts is not guessed."""
