"""One place that validates the whole configuration at startup, and fails fast with a clear message.

Every settings class (the application, GitLab, the engineering step, the sandbox) is loaded here,
and the cross-field facts that no single class can know are checked: a supported provider has a
key, the target project is on the allowlist, the image carries an allowed name, a base branch is
configured instead of guessed. The result is a list of problems with the setting's name and what is
wrong; no value is ever printed (a problem names the setting, never its content).

Two scopes, because the two processes need different things:

* ``api``: the control API (database, LLM providers, harness, retry bounds, policy);
* ``delivery``: the process that runs Engineering, CI, Review and the Draft MR; adds GitLab, the
  allowlist, the sandbox image and the test command.

``require_valid_configuration`` raises ``ConfigurationInvalid`` when there is any error (warnings
are returned, not raised). The API calls it before it serves, ``gtaf_factory.engineering.demo_run`` before it
touches anything, and ``scripts/preflight.py`` reports the same problems.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from dotenv import dotenv_values
from pydantic import ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

Scope = Literal["api", "delivery"]

#: Settings that were replaced by the policy files; setting them has no effect any more.
OBSOLETE = {
    "MAX_CORRECTION_ITERATIONS": "ignored: the limit is review_loop.max_engineering_iterations "
    "in policies/retry_policy.yaml",
}


@dataclass(frozen=True)
class ConfigProblem:
    setting: str
    message: str
    severity: Literal["error", "warning"] = "error"

    def __str__(self) -> str:
        return f"{self.setting}: {self.message}"


class ConfigurationInvalid(Exception):
    """The configuration cannot run this process. ``problems`` says what to fix."""

    def __init__(self, scope: str, problems: list[ConfigProblem]) -> None:
        self.scope = scope
        self.problems = problems
        lines = "\n".join(f"  - {p}" for p in problems if p.severity == "error")
        super().__init__(f"invalid configuration for the {scope} process:\n{lines}")


def _load(problems: list[ConfigProblem], what: str, factory: Callable[[], object]) -> object | None:
    """Build a settings object; a validation error becomes problems naming the fields."""
    try:
        return factory()
    except ValidationError as exc:
        for error in exc.errors():
            field = ".".join(str(part) for part in error["loc"]) or what
            problems.append(ConfigProblem(field.upper(), str(error["msg"])))  # never the input
    except ValueError as exc:
        problems.append(ConfigProblem(what, str(exc)))
    return None


def check_configuration(
    scope: Scope, *, env: Mapping[str, str] | None = None
) -> list[ConfigProblem]:
    from gtaf_factory.agents.engineer.factory import SUPPORTED_HARNESSES
    from gtaf_factory.database.config import Settings
    from gtaf_factory.integrations.llm.factory import SUPPORTED_LLM_PROVIDERS

    environment = {**dotenv_values(".env"), **os.environ} if env is None else env
    problems: list[ConfigProblem] = []

    for name, why in OBSOLETE.items():
        if environment.get(name):
            problems.append(ConfigProblem(name, why, "warning"))

    app = _load(problems, "application settings", Settings)
    if isinstance(app, Settings):
        _check_application(app, problems, SUPPORTED_LLM_PROVIDERS, SUPPORTED_HARNESSES)

    if scope == "delivery":
        _check_delivery(problems, app if isinstance(app, Settings) else None)
    return problems


def _check_application(
    app: object,
    problems: list[ConfigProblem],
    providers: tuple[str, ...],
    harnesses: tuple[str, ...],
) -> None:
    from gtaf_factory.database.config import Settings

    assert isinstance(app, Settings)
    try:
        url = make_url(app.database_url)
        if not url.drivername.startswith("postgresql"):
            problems.append(ConfigProblem("DATABASE_URL", "must be a PostgreSQL URL"))
    except ArgumentError:
        problems.append(ConfigProblem("DATABASE_URL", "is not a valid database URL"))

    for setting, provider in (
        ("LLM_PROVIDER", app.llm_provider),
        ("REVIEWER_LLM_PROVIDER", app.reviewer_llm_provider),
    ):
        if provider.lower() not in providers:
            problems.append(ConfigProblem(setting, f"must be one of {', '.join(providers)}"))
    for setting, model in (
        ("LLM_MODEL", app.llm_model),
        ("REVIEWER_LLM_MODEL", app.reviewer_llm_model),
        ("OPENCODE_MODEL", app.opencode_model),
    ):
        if not model.strip():
            problems.append(ConfigProblem(setting, "must name a model"))
    main_key = app.openrouter_api_key.get_secret_value().strip()
    if app.llm_provider.lower() == "openrouter" and not main_key:
        problems.append(
            ConfigProblem("OPENROUTER_API_KEY", "is required for LLM_PROVIDER=openrouter")
        )
    reviewer_key = (
        app.reviewer_llm_api_key.get_secret_value().strip()
        or app.openrouter_api_key.get_secret_value().strip()
    )
    if app.reviewer_llm_provider.lower() == "openrouter" and not reviewer_key:
        problems.append(
            ConfigProblem(
                "REVIEWER_LLM_API_KEY", "or OPENROUTER_API_KEY is required for the Reviewer"
            )
        )
    if app.reviewer_llm_provider.lower() == "openai_compatible":
        if not app.reviewer_llm_base_url.strip():
            problems.append(
                ConfigProblem("REVIEWER_LLM_BASE_URL", "is required for openai_compatible")
            )
        if not app.reviewer_llm_api_key.get_secret_value().strip():
            problems.append(
                ConfigProblem("REVIEWER_LLM_API_KEY", "is required for openai_compatible")
            )
    from gtaf_factory.factory_common.logging_setup import LEVELS

    if app.log_level.upper() not in LEVELS:
        problems.append(ConfigProblem("LOG_LEVEL", f"must be one of {', '.join(LEVELS)}"))
    if app.coding_harness not in harnesses:
        problems.append(ConfigProblem("CODING_HARNESS", f"must be one of {', '.join(harnesses)}"))
    if app.coding_executor not in ("docker", "host"):
        problems.append(ConfigProblem("CODING_EXECUTOR", "must be docker or host"))
    if app.opencode_timeout_seconds <= 0:
        problems.append(ConfigProblem("OPENCODE_TIMEOUT_SECONDS", "must be positive"))
    for setting, value in (
        ("PM_MAX_VALIDATION_RETRIES", app.pm_max_validation_retries),
        ("DESIGN_MAX_VALIDATION_RETRIES", app.design_max_validation_retries),
    ):
        if value < 0:
            problems.append(ConfigProblem(setting, "must not be negative"))


def _check_delivery(problems: list[ConfigProblem], app: object) -> None:
    from gtaf_factory.integrations.gitlab.config import GitLabSettings
    from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
    from gtaf_factory.sandbox.config import SandboxSettings

    gitlab = _load(problems, "GitLab settings", GitLabSettings)
    engineering = _load(problems, "engineering settings", EngineeringSettings)
    sandbox = _load(problems, "sandbox settings", SandboxSettings)

    if isinstance(gitlab, GitLabSettings):
        for setting, token in (
            ("GITLAB_READ_TOKEN", gitlab.gitlab_read_token),
            ("GITLAB_WRITE_TOKEN", gitlab.gitlab_write_token),
            ("GITLAB_MR_TOKEN", gitlab.gitlab_mr_token),
        ):
            if not token.get_secret_value():
                problems.append(ConfigProblem(setting, "is not set"))
        if not gitlab.gitlab_target_project.strip():
            problems.append(ConfigProblem("GITLAB_TARGET_PROJECT", "is not set"))
        if gitlab.base_branch_override is None:
            problems.append(
                ConfigProblem(
                    "GITLAB_BASE_BRANCH",
                    "is not set (the branch the work starts from is never guessed)",
                )
            )
        if isinstance(engineering, EngineeringSettings):
            target = gitlab.gitlab_target_project.strip().casefold()
            if not engineering.allowed_projects:
                problems.append(ConfigProblem("ENGINEERING_ALLOWED_PROJECTS", "is empty"))
            elif target and target not in engineering.allowed_projects:
                problems.append(
                    ConfigProblem(
                        "ENGINEERING_ALLOWED_PROJECTS", "does not list GITLAB_TARGET_PROJECT"
                    )
                )

    if isinstance(engineering, EngineeringSettings):
        if not engineering.engineering_sandbox_image.strip():
            problems.append(ConfigProblem("ENGINEERING_SANDBOX_IMAGE", "is not set"))
        try:
            if not shlex.split(engineering.engineering_test_command):
                problems.append(ConfigProblem("ENGINEERING_TEST_COMMAND", "is empty"))
        except ValueError:
            problems.append(ConfigProblem("ENGINEERING_TEST_COMMAND", "cannot be parsed"))
        if isinstance(sandbox, SandboxSettings):
            prefixes = tuple(
                p.strip() for p in sandbox.sandbox_image_allowed_prefixes.split(",") if p.strip()
            )
            for setting, image in (
                ("ENGINEERING_SANDBOX_IMAGE", engineering.engineering_sandbox_image),
                ("SANDBOX_IMAGE", sandbox.sandbox_image),
            ):
                if image.strip() and prefixes and not image.startswith(prefixes):
                    problems.append(
                        ConfigProblem(setting, "does not start with an allowed image prefix")
                    )
            if engineering.engineering_sandbox_image != sandbox.sandbox_image:
                problems.append(
                    ConfigProblem(
                        "SANDBOX_IMAGE",
                        "differs from ENGINEERING_SANDBOX_IMAGE (CI and Engineering would use "
                        "different images)",
                        "warning",
                    )
                )


def require_valid_configuration(
    scope: Scope, *, env: Mapping[str, str] | None = None
) -> list[ConfigProblem]:
    """Raise ``ConfigurationInvalid`` on any error; return the warnings otherwise."""
    problems = check_configuration(scope, env=env)
    if any(p.severity == "error" for p in problems):
        raise ConfigurationInvalid(scope, problems)
    return problems
