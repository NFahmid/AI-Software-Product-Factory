"""Settings for the post-workflow self-improving agent (env / .env driven)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class SelfImproveSettings(BaseSettings):
    """Configuration for post-workflow evaluation, hybrid batching, and factory patching."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    # Opt-in: when on, a workflow that reaches a draft MR, fails or escalates queues an evaluation.
    self_improve_enabled: bool = False
    self_improve_mode: Literal["hybrid", "every_run", "manual"] = "hybrid"
    # Run queued evaluations in a background thread while the CLI is open.
    self_improve_background: bool = True

    # Claude Sonnet via OpenRouter (development phase budget ceiling)
    self_improve_judge_model: str = "anthropic/claude-sonnet-5.5"
    self_improve_diagnostician_model: str = "anthropic/claude-sonnet-5.5"
    self_improve_patch_model: str = "openrouter/anthropic/claude-sonnet-5.5"
    self_improve_walk_model: str = "anthropic/claude-sonnet-5.5"
    self_improve_fix_judge_model: str = "anthropic/claude-sonnet-5.5"
    self_improve_temperature: float = Field(default=0.1, ge=0.0, le=1.0)

    # Spend and time limits for one workflow's evaluation (judge + walk + diagnosis together)
    self_improve_max_cost_usd_per_workflow: float = Field(default=1.5, gt=0.0, le=20.0)
    self_improve_job_timeout_s: int = Field(default=2400, ge=60, le=6 * 3600)
    self_improve_stale_after_s: int = Field(default=900, ge=60, le=6 * 3600)
    self_improve_max_attempts: int = Field(default=2, ge=1, le=5)
    # Screenshots sent to the judge per evaluation
    self_improve_max_judge_images: int = Field(default=6, ge=0, le=12)

    # Evaluation pass threshold & hybrid triggers
    self_improve_pass_threshold: int = Field(default=85, ge=0, le=100)
    self_improve_batch_size: int = Field(default=3, ge=1, le=20)
    self_improve_repeat_threshold: int = Field(default=2, ge=1, le=10)

    # Where backups (taken before workflow changes are copied into a demo copy), walk screenshots
    # and run logs live. Empty = the per-user data folder (never inside a checkout or a demo copy).
    self_improve_data_dir: str = ""
    # Kept for older .env files; a relative value is resolved under ``data_dir``.
    self_improve_backup_dir: str = "demo-backups"

    @property
    def data_dir(self) -> Path:
        if self.self_improve_data_dir.strip():
            return Path(self.self_improve_data_dir).expanduser().resolve()
        from platformdirs import user_data_dir

        return Path(user_data_dir("gtaf-factory", appauthor=False)) / "self-improve"

    # Per-machine demo-copy settings (empty = <data dir>/demo-copies.yaml); never in the checkout.
    self_improve_demo_config: str = ""
    # The browser walk's container image (Playwright + Chromium)
    self_improve_walk_image: str = "ai-factory-preview:0.2.0"

    @property
    def demo_config_path(self) -> Path:
        if self.self_improve_demo_config.strip():
            return Path(self.self_improve_demo_config).expanduser().resolve()
        return self.data_dir / "demo-copies.yaml"

    @property
    def backup_root(self) -> Path:
        raw = Path(self.self_improve_backup_dir).expanduser()
        return raw if raw.is_absolute() else self.data_dir / raw


class FactoryRepoSettings(BaseSettings):
    """Credentials and target metadata for opening Draft MRs on the factory GitLab repo.

    Kept separate from ``SelfImproveSettings`` and registered with the redactor on load;
    never passed into any Docker sandbox container.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
    )

    factory_repo_gitlab_token: SecretStr = SecretStr("")
    #: ``<group>/<project>`` of your own GitLab copy of the factory; empty: no self-improvement MRs.
    factory_repo_project: str = ""
    factory_repo_target_branch: str = "main"
    factory_repo_git_author_name: str = ""
    factory_repo_git_author_email: str = ""
    factory_repo_gitlab_url: str = "https://gitlab.com"

    @property
    def token(self) -> str:
        return self.factory_repo_gitlab_token.get_secret_value().strip()

    def problems(self) -> list[str]:
        found: list[str] = []
        if not self.token:
            found.append("FACTORY_REPO_GITLAB_TOKEN is not set")
        if not self.factory_repo_project.strip().strip("/"):
            found.append("FACTORY_REPO_PROJECT is not set")
        if not self.factory_repo_git_author_name.strip():
            found.append("FACTORY_REPO_GIT_AUTHOR_NAME is not set")
        if not self.factory_repo_git_author_email.strip():
            found.append("FACTORY_REPO_GIT_AUTHOR_EMAIL is not set")
        if self.factory_repo_target_branch.strip() in {"", "master"}:
            found.append(
                "FACTORY_REPO_TARGET_BRANCH must name the branch merge requests target (e.g. main)"
            )
        return found


def load_self_improve_settings() -> SelfImproveSettings:
    return SelfImproveSettings()


def load_factory_repo_settings() -> FactoryRepoSettings:
    return FactoryRepoSettings()
