"""Settings for the GitLab integration (pydantic-settings, env / .env driven).

Three logical credentials (read / write / MR) are separate settings even if the
same token value is used for all three during early development. Security
policy (branch prefix and protection, forbidden files, file-size limit,
timeouts, retries) is not configured here: it comes from ``policies/*.yaml``
through the policy engine.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.factory_common.paths import DEFAULT_WORKSPACE_ROOT
from gtaf_factory.integrations.gitlab.errors import ConfigurationError

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class GitLabSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # ``GITLAB_BASE_BRANCH=`` (empty) in .env.example must mean "unset".
        env_ignore_empty=True,
    )

    gitlab_url: str = "https://gitlab.com"
    gitlab_target_project: str = ""
    gitlab_base_branch: str = ""

    gitlab_read_token: SecretStr = SecretStr("")
    gitlab_write_token: SecretStr = SecretStr("")
    gitlab_mr_token: SecretStr = SecretStr("")

    gitlab_bot_name: str = "ai-factory-bot"
    gitlab_bot_email: str = "ai-factory-bot@example.invalid"
    gitlab_allow_elevated_access: bool = False

    factory_workspace_root: str = DEFAULT_WORKSPACE_ROOT

    gitlab_max_diff_bytes: int = Field(default=200_000, gt=0)
    gitlab_clone_depth: int | None = Field(default=None, gt=0)

    @field_validator("gitlab_url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            raise ValueError("GITLAB_URL must be an http(s) URL with a host")
        if parts.username or parts.password:
            raise ValueError("GITLAB_URL must not contain credentials")
        if parts.scheme == "http" and not is_loopback_host(parts.hostname):
            raise ValueError("GITLAB_URL must use https (plain http is only allowed on loopback)")
        return value

    @field_validator("gitlab_bot_name", "gitlab_bot_email")
    @classmethod
    def _validate_identity(cls, value: str) -> str:
        value = value.strip()
        if not value or value.startswith("-") or len(value) > 200:
            raise ValueError("bot identity must be non-empty, <=200 chars and not start with '-'")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("bot identity must not contain control characters")
        return value

    @property
    def base_branch_override(self) -> str | None:
        return self.gitlab_base_branch.strip() or None

    @property
    def gitlab_host(self) -> str:
        return urlsplit(self.gitlab_url).hostname or ""

    def require_target_project(self) -> str:
        project = self.gitlab_target_project.strip()
        if not project:
            raise ConfigurationError(
                "GITLAB_TARGET_PROJECT is not set; set it to a 'group/project' path or numeric ID"
            )
        return project

    def require_tokens(self) -> None:
        missing = [
            env_name
            for env_name, token in (
                ("GITLAB_READ_TOKEN", self.gitlab_read_token),
                ("GITLAB_WRITE_TOKEN", self.gitlab_write_token),
                ("GITLAB_MR_TOKEN", self.gitlab_mr_token),
            )
            if not token.get_secret_value()
        ]
        if missing:
            raise ConfigurationError(f"Missing GitLab credential(s): {', '.join(missing)}")


def is_loopback_host(host: str) -> bool:
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
