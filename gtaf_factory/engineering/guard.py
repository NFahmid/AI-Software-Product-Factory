"""Disposable-repository guard: the pipeline only runs against allowlisted projects.

``E2E_ALLOWED_PROJECTS`` is a comma-separated list of ``group/project`` paths (or
numeric project ids). Empty or unset means refuse to run, so a misconfigured
``GITLAB_TARGET_PROJECT`` can never point the pipeline at a real repository.
"""

from __future__ import annotations

import os
from collections.abc import Collection, Mapping

from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.integrations.gitlab.errors import PolicyViolationError

ENV_NAME = "E2E_ALLOWED_PROJECTS"


class _GuardSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    e2e_allowed_projects: str = ""


def parse_allowed(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    return frozenset(part.strip().casefold() for part in raw.split(",") if part.strip())


def configured_allowlist(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """The allowlist from ``env`` (default: the process environment, then ``.env``)."""
    if env is not None:
        return parse_allowed(env.get(ENV_NAME))
    if os.environ.get(ENV_NAME):
        return parse_allowed(os.environ[ENV_NAME])
    try:
        return parse_allowed(_GuardSettings().e2e_allowed_projects)
    except Exception:
        return frozenset()


def assert_disposable_project(
    project: str,
    allowed: Collection[str] | None = None,
    *,
    resolved: Collection[str] = (),
) -> None:
    """Raise ``PolicyViolationError`` unless ``project`` (and every name it resolved to)
    is on the allowlist."""
    entries = (
        frozenset(a.strip().casefold() for a in allowed if a.strip())
        if allowed is not None
        else configured_allowlist()
    )
    if not entries:
        raise PolicyViolationError(
            f"{ENV_NAME} is empty; refusing to run against any project",
            details={"rule_id": "e2e.allowlist_empty"},
        )
    if str(project).strip().casefold() not in entries:
        raise _not_listed(project)
    # What GitLab resolved the target to (path and numeric id) must match as well.
    names = [str(r).strip().casefold() for r in resolved if str(r).strip()]
    if names and not any(name in entries for name in names):
        raise _not_listed(project)


def _not_listed(project: str) -> PolicyViolationError:
    return PolicyViolationError(
        f"project is not on the {ENV_NAME} allowlist of disposable repositories",
        details={"project": str(project)[:200], "rule_id": "e2e.project_not_allowlisted"},
    )
