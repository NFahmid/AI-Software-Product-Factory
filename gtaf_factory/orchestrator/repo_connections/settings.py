"""Turning a target and its credentials into the settings objects the services already accept.

The delivery stack, the repo profile step and the language-model factories all take their settings
as arguments (``gtaf_factory.engineering.delivery.build_delivery_stack(gl=, eng=)``,
``gtaf_factory.orchestrator.repo_profile.factory.build_repo_profile_service(gitlab_settings=, ...)``,
``gtaf_factory.integrations.llm.factory.build_llm_provider(config)``). A session on another repository builds
its own copies here and passes them in. Nothing is written to ``os.environ``: child processes
(git, OpenCode, the sandbox) only ever receive what their own builders hand them.

The copies are built by validating again (``Model(_env_file=None, **values)``), so a bad value is
rejected exactly like one in ``.env`` would be. Keyword arguments outrank environment variables in
pydantic-settings, so the process environment cannot override the session's choice.
"""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic_settings import BaseSettings

from gtaf_factory.database.config import Settings
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_connections.models import RepoCredentials, RepoTarget

_S = TypeVar("_S", bound=BaseSettings)


def _rebuilt(base: _S, updates: dict[str, Any]) -> _S:
    values = {**base.model_dump(), **updates}
    return type(base)(_env_file=None, **values)  # type: ignore[call-arg]


def gitlab_settings_for(
    target: RepoTarget, credentials: RepoCredentials | None, base: GitLabSettings
) -> GitLabSettings:
    """``base`` (the ``.env`` settings) pointed at ``target``, with its tokens.

    For the ``.env`` default without credentials, ``base`` is returned unchanged.
    """
    if target.is_default and credentials is None:
        return base
    updates: dict[str, Any] = {
        "gitlab_url": target.gitlab_url,
        "gitlab_target_project": target.project_path,
        "gitlab_base_branch": target.base_branch,
        "gitlab_bot_name": target.bot_name,
        "gitlab_bot_email": target.bot_email,
    }
    if credentials is not None:
        updates |= {
            "gitlab_read_token": credentials.gitlab_read,
            "gitlab_write_token": credentials.gitlab_write,
            "gitlab_mr_token": credentials.gitlab_mr,
        }
    return _rebuilt(base, updates)


def app_settings_for(credentials: RepoCredentials | None, base: Settings) -> Settings:
    """``base`` with the connection's own language-model keys, when it has any."""
    if credentials is None:
        return base
    updates: dict[str, Any] = {}
    if credentials.llm_api_key is not None:
        updates["openrouter_api_key"] = credentials.llm_api_key
    if credentials.reviewer_llm_api_key is not None:
        updates["reviewer_llm_api_key"] = credentials.reviewer_llm_api_key
    return _rebuilt(base, updates) if updates else base


def engineering_settings_for(target: RepoTarget, base: EngineeringSettings) -> EngineeringSettings:
    """``base`` with ``target`` added to the allow-list when a person approved the connection.

    The ``.env`` repository stays governed by ``ENGINEERING_ALLOWED_PROJECTS`` alone.
    """
    if target.is_default or not target.allowed:
        return base
    allowed = [p for p in base.engineering_allowed_projects.split(",") if p.strip()]
    if target.project_path.casefold() not in {p.strip().casefold() for p in allowed}:
        allowed.append(target.project_path)
    return _rebuilt(base, {"engineering_allowed_projects": ",".join(allowed)})


__all__ = ["app_settings_for", "engineering_settings_for", "gitlab_settings_for"]
