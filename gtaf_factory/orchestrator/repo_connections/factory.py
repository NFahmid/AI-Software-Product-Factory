"""Building the real ``RepoConnectionService``: the OS secret store and the GitLab checks."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session

from gtaf_factory.factory_common.secret_store import SecretStore, default_secret_store
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.models import RepositoryVerification
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.orchestrator.repo_connections.service import (
    VERIFY_CONTEXT_ID,
    RepoConnectionService,
)
from gtaf_factory.policy_engine import PolicyEngine


def gitlab_verifier(policy: PolicyEngine) -> Callable[[GitLabSettings], RepositoryVerification]:
    """A verifier that runs ``GitLabService.verify_repository`` (read-only) with given settings."""

    def verify(settings: GitLabSettings) -> RepositoryVerification:
        service = GitLabService(settings, policy=policy)
        return service.verify_repository(VERIFY_CONTEXT_ID, force_refresh=True)

    return verify


def build_repo_connection_service(
    db: Session,
    *,
    store: SecretStore | None = None,
    policy: PolicyEngine | None = None,
) -> RepoConnectionService:
    engine = policy or PolicyEngine.from_directory()
    return RepoConnectionService(
        db,
        store or default_secret_store(),
        verifier=gitlab_verifier(engine),
    )


__all__ = ["build_repo_connection_service", "gitlab_verifier"]
