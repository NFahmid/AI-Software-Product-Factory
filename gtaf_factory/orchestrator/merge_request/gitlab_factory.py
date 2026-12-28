"""Building the ``GitLabService`` the MR lifecycle reads with, for the repository of a workflow.

Every path that reads a merge request (CLI, API, timer, webhook) must use the repository the
workflow was created on: merge request numbers repeat between repositories, so reading the wrong
one would report another change's fate. ``MrLifecycleService`` also refuses a merge request whose
URL or branch is not the recorded one (``.env`` may have been pointed elsewhere since).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from functools import lru_cache

from sqlalchemy.orm import Session

from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.secret_store import SecretStore, default_secret_store
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.orchestrator.repo_connections.factory import build_repo_connection_service
from gtaf_factory.orchestrator.repo_connections.service import target_of
from gtaf_factory.orchestrator.repo_connections.settings import gitlab_settings_for
from gtaf_factory.policy_engine import PolicyEngine

#: Where a workflow's GitLab settings come from.
SettingsResolver = Callable[[Session, uuid.UUID], GitLabSettings]


@lru_cache(maxsize=1)
def _store() -> SecretStore:
    """One secret store per process: an in-memory fallback must outlive each request."""
    return default_secret_store()


def workflow_settings(db: Session, workflow_id: uuid.UUID) -> GitLabSettings:
    """The workflow's saved repository connection with its own tokens, or ``.env`` for a workflow
    that has none. A removed connection or missing tokens raise: there is no fallback to another
    repository's settings."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise LookupError(f"no workflow {workflow_id}")
    base = GitLabSettings()
    if workflow.repo_connection_id is None:
        return base
    connections = build_repo_connection_service(db, store=_store())
    row = connections.usable(workflow.repo_connection_id)
    credentials = connections.load_credentials(workflow.repo_connection_id)
    return gitlab_settings_for(target_of(row), credentials, base)


def gitlab_provider(
    db: Session, resolve: SettingsResolver = workflow_settings
) -> Callable[[uuid.UUID], GitLabService]:
    """A provider of one workflow's ``GitLabService``; settings are resolved on demand, so a
    missing credential only matters to the workflow whose repository needs it."""

    def provider(workflow_id: uuid.UUID) -> GitLabService:
        gl = resolve(db, workflow_id)
        policy = PolicyEngine.from_directory(None, workspace_root=gl.factory_workspace_root)
        return GitLabService(gl, policy=policy)

    return provider


__all__ = ["SettingsResolver", "gitlab_provider", "workflow_settings"]
