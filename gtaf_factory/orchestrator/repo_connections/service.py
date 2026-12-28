"""Repository connections: create, verify, load, archive. Secrets go to the secret store only.

Rules this service enforces, whoever calls it:

* **No secret reaches the database.** Rows carry metadata and the outcome of a check (access
  levels, project id, when); tokens and keys go to the ``SecretStore`` keyed by connection id.
* **Verify before trusting.** ``verify`` runs the same read-only checks the delivery half runs
  (``GitLabService.verify_repository``: the project exists, the base branch exists and is
  protected, the write and MR tokens have Developer-level access and not more unless
  ``GITLAB_ALLOW_ELEVATED_ACCESS``). Nothing is created, pushed or changed on GitLab.
* **A token belongs to one project.** Once a connection knows its GitLab project id, credentials
  that resolve to another project are refused (``CredentialMismatchError``), so a workflow can
  never run against another repository by accident.
* **Nothing is hard-deleted.** ``archive`` removes the secrets and marks the row; workflows that
  pointed at it stop with a clear error instead of falling back to the ``.env`` repository.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.repo_connection import LlmKeySource, RepoConnection
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.factory_common.secret_store import SecretKind, SecretStore, delete_all
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.models import RepositoryVerification
from gtaf_factory.orchestrator.repo_connections.models import RepoCredentials, RepoTarget
from gtaf_factory.orchestrator.repo_connections.settings import gitlab_settings_for

#: The id the GitLab layer's audit/policy calls see for a check made outside any workflow.
VERIFY_CONTEXT_ID = "repo-connection-check"

_TERMINAL = {WorkflowState.FAILED, WorkflowState.CANCELLED, WorkflowState.PRODUCT_REJECTED}


class RepoConnectionError(Exception):
    """A connection cannot be used as asked; the message is safe to show (no secrets)."""


class ConnectionNotFoundError(RepoConnectionError):
    pass


class ConnectionArchivedError(RepoConnectionError):
    pass


class MissingCredentialsError(RepoConnectionError):
    """The secret store has no (complete) credentials for this connection."""


class CredentialMismatchError(RepoConnectionError):
    """The credentials resolve to another GitLab project than the connection's."""


#: Runs the read-only GitLab checks with the given settings (``factory.gitlab_verifier``).
Verifier = Callable[[GitLabSettings], RepositoryVerification]


@dataclass(frozen=True, slots=True)
class NewConnection:
    label: str
    gitlab_url: str
    project_path: str
    base_branch: str
    bot_name: str
    bot_email: str


def _now() -> datetime:
    return datetime.now(UTC)


def target_of(row: RepoConnection) -> RepoTarget:
    return RepoTarget(
        label=row.label,
        gitlab_url=row.gitlab_url,
        project_path=row.project_path,
        base_branch=row.base_branch,
        bot_name=row.bot_name,
        bot_email=row.bot_email,
        connection_id=row.connection_id,
        gitlab_project_id=row.gitlab_project_id,
        llm_key_source=row.llm_key_source,
        allowed=row.allowed,
    )


def default_target(gl: GitLabSettings) -> RepoTarget:
    """The ``.env`` repository as a target (never stored)."""
    return RepoTarget(
        label="default",
        gitlab_url=gl.gitlab_url,
        project_path=gl.gitlab_target_project.strip(),
        base_branch=gl.gitlab_base_branch.strip(),
        bot_name=gl.gitlab_bot_name,
        bot_email=gl.gitlab_bot_email,
    )


def verification_record(verification: RepositoryVerification) -> dict[str, Any]:
    """What is kept of a successful check: access levels and facts, never a credential."""
    return {
        "project_id": verification.project_id,
        "path_with_namespace": verification.path_with_namespace,
        "base_branch": verification.base_branch,
        "base_branch_protected": verification.base_branch_protected,
        "write_access_level": verification.write_access_level,
        "mr_access_level": verification.mr_access_level,
        "elevated_access_allowed": verification.elevated_access_allowed,
        "verified_at": verification.verified_at.isoformat(),
    }


def _env_tokens_for(
    row: RepoConnection, values: dict[SecretKind, SecretStr | None]
) -> dict[SecretKind, SecretStr]:
    """The settings file's GitLab tokens, for a connection to the settings file's own repository
    that has none saved.

    A server without an OS keyring keeps saved tokens only for one process, so a connection made
    in the menu has none when the automation service drives it. The settings file already holds
    tokens for its repository (``GITLAB_TARGET_PROJECT``); they are used for that repository
    only, never for another one.
    """
    kinds = (SecretKind.GITLAB_READ, SecretKind.GITLAB_WRITE, SecretKind.GITLAB_MR)
    if all(values.get(kind) is not None for kind in kinds):
        return {}
    gl = GitLabSettings()
    same_repo = (
        gl.gitlab_target_project.strip().lower() == (row.project_path or "").strip().lower()
        and gl.gitlab_url.rstrip("/").lower() == (row.gitlab_url or "").rstrip("/").lower()
    )
    tokens = {
        SecretKind.GITLAB_READ: gl.gitlab_read_token,
        SecretKind.GITLAB_WRITE: gl.gitlab_write_token,
        SecretKind.GITLAB_MR: gl.gitlab_mr_token,
    }
    if not same_repo or not all(token.get_secret_value() for token in tokens.values()):
        return {}
    return {kind: tokens[kind] for kind in kinds if values.get(kind) is None}


class RepoConnectionService:
    def __init__(self, db: Session, store: SecretStore, *, verifier: Verifier) -> None:
        self._db = db
        self._store = store
        self._verifier = verifier

    @property
    def store(self) -> SecretStore:
        return self._store

    # -- reading ----------------------------------------------------------------------------

    def list(self, *, include_archived: bool = False) -> list[RepoConnection]:
        query = select(RepoConnection).order_by(RepoConnection.label)
        if not include_archived:
            query = query.where(RepoConnection.archived_at.is_(None))
        return list(self._db.scalars(query))

    def get(self, connection_id: uuid.UUID) -> RepoConnection:
        row = self._db.get(RepoConnection, connection_id)
        if row is None:
            raise ConnectionNotFoundError(f"no repository connection {connection_id}")
        return row

    def find(self, key: str) -> RepoConnection | None:
        """A live connection by label or project path (case-insensitive)."""
        wanted = key.strip().casefold()
        for row in self.list():
            if wanted in (row.label.casefold(), row.project_path.casefold()):
                return row
        return None

    def usable(self, connection_id: uuid.UUID) -> RepoConnection:
        row = self.get(connection_id)
        if row.archived_at is not None:
            raise ConnectionArchivedError(
                f"repository connection '{row.label}' ({row.project_path}) was removed; "
                "workflows that used it cannot continue"
            )
        return row

    def load_credentials(self, connection_id: uuid.UUID) -> RepoCredentials:
        """The connection's secrets from the store; ``MissingCredentialsError`` if incomplete."""
        row = self.usable(connection_id)
        values = {kind: self._store.get(connection_id, kind) for kind in SecretKind}
        values.update(_env_tokens_for(row, values))
        missing = [
            kind.value
            for kind in (SecretKind.GITLAB_READ, SecretKind.GITLAB_WRITE, SecretKind.GITLAB_MR)
            if values[kind] is None
        ]
        if row.llm_key_source is LlmKeySource.CONNECTION and values[SecretKind.LLM_API_KEY] is None:
            missing.append(SecretKind.LLM_API_KEY.value)
        if missing:
            raise MissingCredentialsError(
                f"no saved {', '.join(missing)} for '{row.label}' ({row.project_path}) in "
                f"{self._store.description}"
            )
        read, write, mr = (
            values[SecretKind.GITLAB_READ],
            values[SecretKind.GITLAB_WRITE],
            values[SecretKind.GITLAB_MR],
        )
        assert read is not None and write is not None and mr is not None
        uses_own_llm_key = row.llm_key_source is LlmKeySource.CONNECTION
        return RepoCredentials(
            gitlab_read=read,
            gitlab_write=write,
            gitlab_mr=mr,
            llm_api_key=values[SecretKind.LLM_API_KEY] if uses_own_llm_key else None,
            reviewer_llm_api_key=(
                values[SecretKind.REVIEWER_LLM_API_KEY] if uses_own_llm_key else None
            ),
        )

    def workflows_using(self, connection_id: uuid.UUID, *, active_only: bool = True) -> int:
        query = select(Workflow).where(Workflow.repo_connection_id == connection_id)
        rows = list(self._db.scalars(query))
        if active_only:
            rows = [w for w in rows if w.current_state not in _TERMINAL]
        return len(rows)

    # -- checking ---------------------------------------------------------------------------

    def verify(
        self,
        target: RepoTarget,
        credentials: RepoCredentials,
        base: GitLabSettings,
    ) -> RepositoryVerification:
        """Run the read-only GitLab checks with ``credentials``; never stores anything.

        Raises ``CredentialMismatchError`` when ``target`` already knows its project id and the
        credentials resolve to another project. GitLab errors propagate (their messages are
        already redacted by the GitLab layer).
        """
        for value in credentials.values():
            default_redactor.register(value)
        verification = self._verifier(gitlab_settings_for(target, credentials, base))
        if (
            target.gitlab_project_id is not None
            and verification.project_id != target.gitlab_project_id
        ):
            raise CredentialMismatchError(
                f"these credentials open GitLab project {verification.project_id}, but "
                f"'{target.label}' is project {target.gitlab_project_id}; refusing them"
            )
        return verification

    # -- writing ----------------------------------------------------------------------------

    def create(
        self,
        new: NewConnection,
        credentials: RepoCredentials,
        verification: RepositoryVerification,
        *,
        created_by: str,
        allowed: bool,
        save_secrets: bool,
    ) -> RepoConnection:
        """Store a verified connection; its secrets go to the store when ``save_secrets``.

        Without ``save_secrets`` the secrets are still put in the store when it is the in-memory
        one (this session only); with a persistent store they are simply not written.
        """
        project = verification.path_with_namespace  # GitLab's spelling, not what was typed
        if self.find(project) is not None or self.find(new.label) is not None:
            raise RepoConnectionError(
                f"a connection for '{new.label}' / {project} already exists; "
                "update its credentials instead"
            )
        now = _now()
        fields: dict[str, Any] = {
            "label": new.label,
            "gitlab_url": new.gitlab_url,
            "project_path": project,
            "gitlab_project_id": verification.project_id,
            "base_branch": verification.base_branch,
            "bot_name": new.bot_name,
            "bot_email": new.bot_email,
            "llm_key_source": (
                LlmKeySource.CONNECTION if credentials.llm_api_key else LlmKeySource.ENV_DEFAULT
            ),
            "allowed": allowed,
            "approved_by": created_by if allowed else None,
            "approved_at": now if allowed else None,
            "verification": verification_record(verification),
            "last_verified_at": now,
            "created_by": created_by,
        }
        # A removed connection for the same repository is brought back (the table is unique on
        # URL + project), keeping its id so old workflows find it again.
        archived = self._db.scalars(
            select(RepoConnection).where(
                RepoConnection.gitlab_url == new.gitlab_url,
                RepoConnection.project_path == project,
            )
        ).first()
        if archived is not None:
            for name, value in fields.items():
                setattr(archived, name, value)
            archived.archived_at = None
            row = archived
        else:
            row = RepoConnection(**fields)
            self._db.add(row)
        self._db.flush()
        if save_secrets or not self._store.persistent:
            self._save_secrets(row.connection_id, credentials)
        return row

    def update_credentials(
        self,
        connection_id: uuid.UUID,
        credentials: RepoCredentials,
        verification: RepositoryVerification,
        *,
        save_secrets: bool,
    ) -> RepoConnection:
        row = self.usable(connection_id)
        if row.gitlab_project_id is not None and verification.project_id != row.gitlab_project_id:
            raise CredentialMismatchError(
                f"these credentials open another GitLab project than '{row.label}'; refusing them"
            )
        row.gitlab_project_id = verification.project_id
        row.verification = verification_record(verification)
        row.last_verified_at = _now()
        row.llm_key_source = (
            LlmKeySource.CONNECTION if credentials.llm_api_key else LlmKeySource.ENV_DEFAULT
        )
        self._db.flush()
        if save_secrets or not self._store.persistent:
            delete_all(self._store, connection_id)
            self._save_secrets(connection_id, credentials)
        return row

    def record_verification(
        self, connection_id: uuid.UUID, verification: RepositoryVerification
    ) -> None:
        row = self.usable(connection_id)
        row.verification = verification_record(verification)
        row.last_verified_at = _now()
        self._db.flush()

    def set_allowed(self, connection_id: uuid.UUID, allowed: bool, *, by: str) -> None:
        row = self.usable(connection_id)
        row.allowed = allowed
        row.approved_by = by if allowed else None
        row.approved_at = _now() if allowed else None
        self._db.flush()

    def archive(self, connection_id: uuid.UUID) -> None:
        """Remove the secrets and retire the row (never a hard delete)."""
        row = self.get(connection_id)
        delete_all(self._store, connection_id)
        if row.archived_at is None:
            row.archived_at = _now()
            row.allowed = False
        self._db.flush()

    def forget_secrets(self, connection_id: uuid.UUID) -> None:
        delete_all(self._store, connection_id)

    def _save_secrets(self, connection_id: uuid.UUID, credentials: RepoCredentials) -> None:
        pairs = [
            (SecretKind.GITLAB_READ, credentials.gitlab_read),
            (SecretKind.GITLAB_WRITE, credentials.gitlab_write),
            (SecretKind.GITLAB_MR, credentials.gitlab_mr),
            (SecretKind.LLM_API_KEY, credentials.llm_api_key),
            (SecretKind.REVIEWER_LLM_API_KEY, credentials.reviewer_llm_api_key),
        ]
        for kind, value in pairs:
            if value is not None and value.get_secret_value():
                self._store.set(connection_id, kind, value)


__all__ = [
    "VERIFY_CONTEXT_ID",
    "ConnectionArchivedError",
    "ConnectionNotFoundError",
    "CredentialMismatchError",
    "MissingCredentialsError",
    "NewConnection",
    "RepoConnectionError",
    "RepoConnectionService",
    "Verifier",
    "default_target",
    "target_of",
    "verification_record",
]
