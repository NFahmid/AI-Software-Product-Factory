"""ClickUp settings, read from the environment / ``.env``.

The integration is OFF unless both values are set and ``CLICKUP_ENABLED`` is not false. Remove
either value, or set ``CLICKUP_ENABLED=false``, and the factory stops talking to ClickUp (and
nothing else changes). The switch exists because an empty ``CLICKUP_API_TOKEN=`` in the
environment counts as unset (``env_ignore_empty``) and so cannot override a token in ``.env``.

``CLICKUP_ENABLED``         ``false`` switches the integration off whatever the other two say

``CLICKUP_API_TOKEN``       the personal API token (``pk_...``) of the ClickUp user the factory acts as
``CLICKUP_ROOT_FOLDER_ID``  the one ClickUp folder the factory may write in (the ``Automation`` folder)

Everything the factory creates lives inside that folder; see ``client.py`` for how that is enforced.
"""

from __future__ import annotations

from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

API_BASE = "https://api.clickup.com/api/v2"


class ClickUpSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    # The off switch: ``CLICKUP_ENABLED=false`` wins over a token and folder set elsewhere.
    clickup_enabled: bool = True
    # SecretStr: never shown by repr(), logs or tracebacks.
    clickup_api_token: SecretStr = SecretStr("")
    clickup_root_folder_id: str = ""
    # How a repository shows up inside the root folder: ``folder`` (a sub-folder named after the
    # repository, holding one "Workflows" list; needs sub-folders enabled in the workspace) or
    # ``list`` (one list named after the repository, directly in the root folder).
    clickup_repo_container: Literal["folder", "list"] = "folder"
    # Seconds to wait for one ClickUp call. Short on purpose: ClickUp is never allowed to slow a
    # workflow down for long.
    clickup_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    # Where a person can open the review page (an address that is reachable by the team), shown as
    # a link in the task when set. Empty: no link. ``{workflow_id}`` is replaced by the id.
    clickup_review_url_template: str = ""

    @field_validator("clickup_root_folder_id")
    @classmethod
    def _digits_only(cls, value: str) -> str:
        value = value.strip()
        if value and not value.isdigit():
            raise ValueError("CLICKUP_ROOT_FOLDER_ID must be the folder's numeric id")
        return value

    @field_validator("clickup_review_url_template")
    @classmethod
    def _https_template(cls, value: str) -> str:
        value = value.strip()
        if value and not value.startswith(("https://", "http://")):
            raise ValueError("CLICKUP_REVIEW_URL_TEMPLATE must be an http(s) address")
        return value

    @property
    def enabled(self) -> bool:
        return (
            self.clickup_enabled
            and bool(self.clickup_api_token.get_secret_value().strip())
            and bool(self.clickup_root_folder_id)
        )

    @property
    def token(self) -> str:
        return self.clickup_api_token.get_secret_value().strip()


def load_settings() -> ClickUpSettings:
    """Read the settings now (not at import), so a changed ``.env`` is seen by a new process."""
    return ClickUpSettings()
