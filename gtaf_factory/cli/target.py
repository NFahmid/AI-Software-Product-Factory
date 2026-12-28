"""Which repository this CLI session works on, and with which credentials.

At start-up the person picks the ``.env`` repository or a saved connection (``gtaf_factory.cli.screens.repos``).
That choice is the *session target*: new workflows are created on it. An existing workflow always
runs on the repository it was created on (``Workflow.repo_connection_id``), whatever the session
target is, so resuming an old workflow never sends it to another repository.

``SessionTargets`` turns "this workflow" into the settings objects the services take
(``ResolvedSettings``), loading the connection's secrets from the OS store, or from what was typed
earlier in this session. Secrets typed in this session but not saved stay in this object only, for
the life of the process.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_connections.models import RepoCredentials, RepoTarget
from gtaf_factory.orchestrator.repo_connections.service import (
    RepoConnectionService,
    default_target,
    target_of,
)
from gtaf_factory.orchestrator.repo_connections.settings import (
    app_settings_for,
    engineering_settings_for,
    gitlab_settings_for,
)


@dataclass(frozen=True, slots=True)
class ResolvedSettings:
    """The settings one workflow's services are built with."""

    target: RepoTarget
    gitlab: GitLabSettings
    engineering: EngineeringSettings
    app: Settings

    def delivery_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``gtaf_factory.engineering.delivery.build_delivery_stack``."""
        return {"gl": self.gitlab, "eng": self.engineering, "app": self.app}

    def profile_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for ``build_repo_profile_service`` (``gtaf_factory.orchestrator.repo_profile``)."""
        return {
            "config": self.app,
            "gitlab_settings": self.gitlab,
            "engineering_settings": self.engineering,
        }


class SessionTargets:
    def __init__(
        self,
        connections: Callable[[Session], RepoConnectionService],
        *,
        base_gitlab: Callable[[], GitLabSettings],
        base_engineering: Callable[[], EngineeringSettings],
        base_app: Settings,
    ) -> None:
        self._connections = connections
        self._base_gitlab = base_gitlab
        self._base_engineering = base_engineering
        self._base_app = base_app
        self._typed: dict[uuid.UUID, RepoCredentials] = {}
        self._target: RepoTarget | None = None

    # -- the session target ------------------------------------------------------------------

    def connections(self, db: Session) -> RepoConnectionService:
        return self._connections(db)

    def base_gitlab(self) -> GitLabSettings:
        return self._base_gitlab()

    @property
    def target(self) -> RepoTarget:
        """The repository new workflows are created on (the ``.env`` one until chosen)."""
        if self._target is None:
            self._target = self._env_default()
        return self._target

    def _env_default(self) -> RepoTarget:
        try:
            return default_target(self._base_gitlab())
        except ValidationError:
            # A broken GitLab section in .env must not stop PM-only work; delivery reports it.
            return RepoTarget(
                label="default",
                gitlab_url="",
                project_path="",
                base_branch="",
                bot_name="",
                bot_email="",
            )

    def choose(self, target: RepoTarget, credentials: RepoCredentials | None = None) -> None:
        self._target = target
        if credentials is not None and target.connection_id is not None:
            self.remember(target.connection_id, credentials)

    def use_default(self) -> RepoTarget:
        """Switch the session to the ``.env`` repository (read again from ``.env``)."""
        self._target = self._env_default()
        return self._target

    def reload_defaults(self) -> None:
        """``.env`` was edited: a session on the ``.env`` repository follows the new values."""
        if self._target is None or self._target.is_default:
            self._target = self._env_default()

    def remember(self, connection_id: uuid.UUID, credentials: RepoCredentials) -> None:
        """Keep credentials typed in this session (saved or not) for the rest of the process."""
        for value in credentials.values():
            default_redactor.register(value)
        self._typed[connection_id] = credentials

    def forget(self, connection_id: uuid.UUID) -> None:
        self._typed.pop(connection_id, None)

    # -- resolving a workflow ----------------------------------------------------------------

    def target_of_workflow(self, db: Session, workflow_id: uuid.UUID) -> RepoTarget:
        workflow = db.get(Workflow, workflow_id)
        if workflow is None:
            raise LookupError(f"No workflow {workflow_id}.")
        if workflow.repo_connection_id is None:
            return default_target(self._base_gitlab())
        return target_of(self.connections(db).usable(workflow.repo_connection_id))

    def target_for_connection(self, db: Session, connection_id: uuid.UUID | None) -> RepoTarget:
        """The target of a saved connection, or the ``.env`` one for ``None`` (what a workflow with
        no ``repo_connection_id`` uses)."""
        if connection_id is None:
            return default_target(self._base_gitlab())
        return target_of(self.connections(db).usable(connection_id))

    def credentials_for(self, db: Session, target: RepoTarget) -> RepoCredentials | None:
        """None for the ``.env`` default; otherwise typed-this-session, else the OS store.

        Raises ``MissingCredentialsError`` when neither has them (the screen then asks).
        """
        if target.connection_id is None:
            return None
        typed = self._typed.get(target.connection_id)
        if typed is not None:
            return typed
        return self.connections(db).load_credentials(target.connection_id)

    def resolve(self, db: Session, target: RepoTarget) -> ResolvedSettings:
        credentials = self.credentials_for(db, target)
        return ResolvedSettings(
            target=target,
            gitlab=gitlab_settings_for(target, credentials, self._base_gitlab()),
            engineering=engineering_settings_for(target, self._base_engineering()),
            app=app_settings_for(credentials, self._base_app),
        )

    def for_workflow(self, db: Session, workflow_id: uuid.UUID) -> ResolvedSettings:
        return self.resolve(db, self.target_of_workflow(db, workflow_id))


__all__ = ["ResolvedSettings", "SessionTargets"]
