"""The repository a session works on, and the credentials it works with.

``RepoTarget`` is non-secret (it may be printed, logged and stored). ``RepoCredentials`` holds only
``SecretStr`` values: ``repr()`` and ``str()`` never show them, and code reads a value with
``get_secret_value()`` at the one place it is handed to a client.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from pydantic import SecretStr

from gtaf_factory.database.models.repo_connection import LlmKeySource


@dataclass(frozen=True, slots=True)
class RepoTarget:
    """Where work happens: the ``.env`` default (``connection_id`` None) or a saved connection."""

    label: str
    gitlab_url: str
    project_path: str
    base_branch: str
    bot_name: str
    bot_email: str
    connection_id: uuid.UUID | None = None
    gitlab_project_id: int | None = None
    llm_key_source: LlmKeySource = LlmKeySource.ENV_DEFAULT
    allowed: bool = False

    @property
    def is_default(self) -> bool:
        return self.connection_id is None

    def describe(self) -> str:
        where = f"{self.project_path} @ {self.base_branch or '(base branch not set)'}"
        return f"{where} (.env default)" if self.is_default else f"{where} ({self.label})"


@dataclass(frozen=True, slots=True)
class RepoCredentials:
    """The secrets a connection's workflows use. LLM keys are None when the ``.env`` ones apply."""

    gitlab_read: SecretStr
    gitlab_write: SecretStr
    gitlab_mr: SecretStr
    llm_api_key: SecretStr | None = None
    reviewer_llm_api_key: SecretStr | None = None

    def values(self) -> list[str]:
        """Every secret value, for exact-value redaction (never for display)."""
        found = [
            self.gitlab_read,
            self.gitlab_write,
            self.gitlab_mr,
            self.llm_api_key,
            self.reviewer_llm_api_key,
        ]
        return [s.get_secret_value() for s in found if s is not None and s.get_secret_value()]


__all__ = ["RepoCredentials", "RepoTarget"]
