"""Editing user-configurable ``.env`` settings and feature toggles from the CLI, safely.

Only the keys in ``EDITABLE`` can be changed (pipeline toggles, preview/local copy switches,
models, timeouts, repository defaults, ClickUp and self-improvement settings): nothing that
weakens a security policy (sandbox network, bridge mode, elevated GitLab access, workspace mounts)
is editable here.

Every change is:

* **validated first**: the merged settings are validated against ``Settings``, ``GitLabSettings``,
  ``EngineeringSettings``, ``SelfImproveSettings``, ``FactoryRepoSettings`` and ``ClickUpSettings``;
  any invalid value is refused and ``.env`` is left untouched;
* **written atomically**: flushed to a temporary file next to ``.env`` and replaced atomically,
  with no plaintext backup copy left behind;
* **minimal**: only changed lines are rewritten; comments and ordering stay byte for byte;
* **refused when ``.env`` is not git-ignored**, so secrets can never be committed by accident.

Secret values are never returned for display: ``describe`` shows ``"set"`` / ``"not set"`` only.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dotenv import dotenv_values
from pydantic import ValidationError

from gtaf_factory.database.config import Settings
from gtaf_factory.integrations.clickup.config import ClickUpSettings
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.self_improve.config import (
    FactoryRepoSettings,
    SelfImproveSettings,
)

if TYPE_CHECKING:
    from gtaf_factory.cli.context import CliContext

GIT_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class EnvKey:
    name: str
    description: str
    secret: bool = False
    kind: str = "str"  # "bool" | "choice" | "int" | "float" | "str"
    choices: tuple[str, ...] = ()
    category: str = "models"
    default: str = ""


def _factory_repo_keys() -> tuple[EnvKey, ...]:
    """Derive FactoryRepoSettings keys from its model fields (avoids hard-coded env literals)."""
    meta: dict[str, tuple[str, bool, str]] = {
        "gitlab_url": ("Factory repo GitLab URL (https)", False, "https://gitlab.com"),
        "project": (
            "Factory repo path for self-improve MRs",
            False,
            "",
        ),
        "target_branch": ("Factory repo target branch", False, "main"),
        "gitlab_token": ("Factory repo GitLab token", True, ""),
        "git_author_name": ("Factory repo commit author name", False, ""),
        "git_author_email": ("Factory repo commit author email", False, ""),
    }
    out: list[EnvKey] = []
    for field_name in FactoryRepoSettings.model_fields:
        suffix = field_name.removeprefix("factory_repo_")
        desc, is_secret, default = meta.get(suffix, (suffix, False, ""))
        out.append(
            EnvKey(
                name=field_name.upper(),
                description=desc,
                secret=is_secret,
                kind="str",
                category="integrations",
                default=default,
            )
        )
    return tuple(out)


EDITABLE: tuple[EnvKey, ...] = (
    # --- Pipeline & Agent Toggles ---
    EnvKey(
        "INVESTIGATION_ENABLED",
        "read existing code before the Design agent writes a design",
        kind="bool",
        category="pipeline",
        default="true",
    ),
    EnvKey(
        "REPO_PROFILE_ENABLED",
        "analyse and pin a repository snapshot before the PM agent runs",
        kind="bool",
        category="pipeline",
        default="true",
    ),
    EnvKey(
        "PROFILE_DATA_SAMPLES_ENABLED",
        "include masked SQLite sample values in repository profile facts",
        kind="bool",
        category="pipeline",
        default="true",
    ),
    EnvKey(
        "ENVIRONMENT_AUTO_SETUP",
        "auto-approve drafted CI checks and build missing stack images",
        kind="bool",
        category="pipeline",
        default="true",
    ),
    EnvKey(
        "REVIEWER_INDEPENDENCE_POLICY",
        "whether Reviewer must use a different model than Engineering",
        kind="choice",
        choices=("require_different", "prefer_different", "allow_same"),
        category="pipeline",
        default="require_different",
    ),
    EnvKey(
        "PROJECT_PIPELINE_ENABLED",
        "read target project's GitLab CI pipeline status for Draft MRs",
        kind="bool",
        category="pipeline",
        default="true",
    ),
    EnvKey(
        "NETWORK_WAIT_ENABLED",
        "pause and retry with backoff when the internet connection drops",
        kind="bool",
        category="pipeline",
        default="true",
    ),
    EnvKey(
        "ENGINEERING_PUSH_ON_TEST_FAILURE",
        "push failing post-run branch for inspection (still marked failed)",
        kind="bool",
        category="pipeline",
        default="false",
    ),
    # --- Preview, Local Copies & Visual UI Checks ---
    EnvKey(
        "LOCAL_COPY_ENABLED",
        "keep local repository clones and per-workflow versions in local_copies/",
        kind="bool",
        category="preview",
        default="true",
    ),
    EnvKey(
        "LOCAL_COPY_SOFT_LIMIT_GB",
        "warn when local_copies/ exceeds this size (GB)",
        kind="float",
        category="preview",
        default="5.0",
    ),
    EnvKey(
        "LOCAL_PREVIEW_APP_ENABLED",
        "allow running the target app live in a local sandbox preview container",
        kind="bool",
        category="preview",
        default="false",
    ),
    EnvKey(
        "UI_PREVIEW_ENABLED",
        "capture before/after UI screenshots and run visual review when configured",
        kind="bool",
        category="preview",
        default="true",
    ),
    # --- Models, Keys & Runtime Budgets ---
    EnvKey("OPENROUTER_API_KEY", "language-model API key", secret=True, category="models"),
    EnvKey(
        "LLM_MODEL",
        "PM / Design model",
        category="models",
        default="deepseek/deepseek-v4-pro",
    ),
    EnvKey(
        "LLM_FALLBACK_MODELS",
        "fallback models on rate-limit (comma-separated)",
        category="models",
    ),
    EnvKey(
        "OPENCODE_MODEL",
        "Engineering (OpenCode) model",
        category="models",
        default="openrouter/deepseek/deepseek-v4.1-flash",
    ),
    EnvKey(
        "OPENCODE_TIMEOUT_SECONDS",
        "max seconds per Engineering OpenCode run",
        kind="int",
        category="models",
        default="600",
    ),
    EnvKey(
        "OPENCODE_SANDBOX_MEMORY",
        "memory limit for coding container (e.g. 3g; empty = policy default)",
        category="models",
    ),
    EnvKey(
        "CODING_HARNESS",
        "coding agent harness",
        kind="choice",
        choices=("opencode", "fake"),
        category="models",
        default="opencode",
    ),
    EnvKey(
        "REVIEWER_LLM_MODEL",
        "Reviewer model",
        category="models",
        default="deepseek/deepseek-v4-pro",
    ),
    EnvKey(
        "REVIEWER_LLM_MODEL_ACCESS",
        "Reviewer model override for access/auth stories (empty = main Reviewer)",
        category="models",
    ),
    EnvKey(
        "REVIEWER_LLM_API_KEY",
        "Reviewer API key (empty: the main key)",
        secret=True,
        category="models",
    ),
    EnvKey(
        "REVIEWER_TEMPERATURE",
        "Reviewer sampling temperature",
        kind="float",
        category="models",
        default="0.1",
    ),
    EnvKey(
        "VISUAL_REVIEW_MODEL",
        "vision-capable model for UI screenshots & image attachments",
        category="models",
        default="anthropic/claude-sonnet-5.5",
    ),
    # --- Default GitLab Repository ---
    EnvKey(
        "GITLAB_URL",
        "GitLab instance URL (https)",
        category="gitlab",
        default="https://gitlab.com",
    ),
    EnvKey("GITLAB_TARGET_PROJECT", "default repository (group/project)", category="gitlab"),
    EnvKey("GITLAB_BASE_BRANCH", "branch work starts from", category="gitlab"),
    EnvKey("GITLAB_READ_TOKEN", "GitLab read token", secret=True, category="gitlab"),
    EnvKey("GITLAB_WRITE_TOKEN", "GitLab write (push) token", secret=True, category="gitlab"),
    EnvKey("GITLAB_MR_TOKEN", "GitLab merge-request token", secret=True, category="gitlab"),
    EnvKey("GITLAB_BOT_NAME", "commit author name", category="gitlab", default="ai-factory-bot"),
    EnvKey("GITLAB_BOT_EMAIL", "commit author email", category="gitlab"),
    EnvKey(
        "ENGINEERING_ALLOWED_PROJECTS",
        "repositories the factory may push to (comma list)",
        category="gitlab",
    ),
    # --- Self-Improvement & Post-Workflow Evaluation ---
    EnvKey(
        "SELF_IMPROVE_ENABLED",
        "queue post-workflow evaluation after Draft MR, failure or escalation",
        kind="bool",
        category="self_improve",
        default="false",
    ),
    EnvKey(
        "SELF_IMPROVE_BACKGROUND",
        "run queued evaluations automatically in background while CLI is open",
        kind="bool",
        category="self_improve",
        default="true",
    ),
    EnvKey(
        "SELF_IMPROVE_MODE",
        "when findings trigger a factory improvement proposal",
        kind="choice",
        choices=("hybrid", "every_run", "manual"),
        category="self_improve",
        default="hybrid",
    ),
    EnvKey(
        "SELF_IMPROVE_PASS_THRESHOLD",
        "evaluation score (0-100) considered passing",
        kind="int",
        category="self_improve",
        default="85",
    ),
    EnvKey(
        "SELF_IMPROVE_MAX_COST_USD_PER_WORKFLOW",
        "spend ceiling (USD) per workflow evaluation",
        kind="float",
        category="self_improve",
        default="1.5",
    ),
    EnvKey(
        "SELF_IMPROVE_JUDGE_MODEL",
        "judge model for post-workflow requirement grading",
        category="self_improve",
        default="anthropic/claude-sonnet-5.5",
    ),
    # --- ClickUp & Factory Repo Integrations ---
    EnvKey(
        "CLICKUP_API_TOKEN",
        "ClickUp personal API token (pk_...)",
        secret=True,
        category="integrations",
    ),
    EnvKey(
        "CLICKUP_ROOT_FOLDER_ID",
        "ClickUp numeric root folder ID",
        category="integrations",
    ),
    EnvKey(
        "CLICKUP_REPO_CONTAINER",
        "how repositories map inside ClickUp folder",
        kind="choice",
        choices=("folder", "list"),
        category="integrations",
        default="folder",
    ),
    EnvKey(
        "CLICKUP_REVIEW_URL_TEMPLATE",
        "optional review link template with {workflow_id}",
        category="integrations",
    ),
    *_factory_repo_keys(),
)

_BY_NAME = {k.name: k for k in EDITABLE}
_LINE_RE = re.compile(r"^(?P<lead>\s*(?:export\s+)?)(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=")
_SAFE_UNQUOTED = re.compile(r"^[A-Za-z0-9_./:@,+\-=]*$")
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})


class EnvFileError(Exception):
    """The change was refused; ``.env`` is unchanged. The message never contains a value."""


def editable(name: str) -> EnvKey:
    try:
        return _BY_NAME[name]
    except KeyError:
        raise EnvFileError(f"{name} cannot be changed from the CLI") from None


def keys_in_category(category: str) -> list[EnvKey]:
    return [k for k in EDITABLE if k.category == category]


def read_values(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    return {k: v or "" for k, v in dotenv_values(path).items()}


def effective_value(key: EnvKey, values: dict[str, str]) -> str:
    """Current string value from ``.env`` (or process env, else ``key.default``)."""
    raw = os.environ.get(key.name)
    if raw is None or raw == "":
        raw = values.get(key.name, "")
    return raw if raw != "" else key.default


def effective_bool(key: EnvKey, values: dict[str, str]) -> bool:
    return effective_value(key, values).strip().lower() in _TRUE_STRINGS


def describe(path: Path, *, category: str | None = None) -> list[tuple[EnvKey, str]]:
    """Each editable key with what may be shown of its value (secrets: set / not set)."""
    values = read_values(path)
    shown: list[tuple[EnvKey, str]] = []
    for key in EDITABLE:
        if category is not None and key.category != category:
            continue
        value = values.get(key.name, "")
        if key.secret:
            shown.append((key, "set" if (value or os.environ.get(key.name)) else "not set"))
        else:
            shown.append((key, value or (f"{key.default} (default)" if key.default else "(empty)")))
    return shown


def is_git_ignored(path: Path) -> bool | None:
    """True / False from ``git check-ignore``; None when ``path`` is not in a git work tree."""
    try:
        done = subprocess.run(  # noqa: S603, S607 - fixed argument list, no shell
            ["git", "check-ignore", "-q", "--", path.name],
            cwd=path.parent,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    return None  # 128: not a git repository


def _quoted(value: str) -> str:
    if _SAFE_UNQUOTED.fullmatch(value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _check_value(name: str, value: str) -> None:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise EnvFileError(f"{name}: control characters and line breaks are not allowed")
    if value != value.strip():
        raise EnvFileError(f"{name}: remove the spaces around the value")
    key = editable(name)
    if key.kind == "choice" and value and value not in key.choices:
        allowed = ", ".join(key.choices)
        raise EnvFileError(f"{name}: choose one of {allowed}")


def _validate(merged: dict[str, str]) -> None:
    fields: dict[str, Any] = {k.lower(): v for k, v in merged.items()}
    non_empty: dict[str, Any] = {k: v for k, v in fields.items() if v != ""}
    for model in (Settings, GitLabSettings, EngineeringSettings):
        try:
            model(_env_file=None, **fields)  # type: ignore[call-arg]
        except ValidationError as exc:
            names = sorted({str(err["loc"][0]).upper() for err in exc.errors() if err["loc"]})
            raise EnvFileError(f"invalid value for {', '.join(names) or 'a setting'}") from None
    for ignore_empty_model in (SelfImproveSettings, FactoryRepoSettings, ClickUpSettings):
        try:
            ignore_empty_model(_env_file=None, **non_empty)  # type: ignore[call-arg]
        except ValidationError as exc:
            names = sorted({str(err["loc"][0]).upper() for err in exc.errors() if err["loc"]})
            raise EnvFileError(f"invalid value for {', '.join(names) or 'a setting'}") from None


def apply(path: Path, updates: dict[str, str]) -> list[str]:
    """Write ``updates`` into ``path``; returns the names that actually changed."""
    for name, value in updates.items():
        editable(name)
        _check_value(name, value)
    if is_git_ignored(path) is False:
        raise EnvFileError(f"{path.name} is not git-ignored; refusing to write credentials to it")
    current = read_values(path)
    changed = [n for n, v in updates.items() if current.get(n, "") != v]
    if not changed:
        return []
    _validate({**current, **updates})

    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines(keepends=True)
    done: set[str] = set()
    for index, line in enumerate(lines):
        match = _LINE_RE.match(line)
        if match is None or match["key"] not in changed or match["key"] in done:
            continue
        ending = "\r\n" if line.endswith("\r\n") else "\n"
        lines[index] = f"{match['lead']}{match['key']}={_quoted(updates[match['key']])}{ending}"
        done.add(match["key"])
    missing = [n for n in changed if n not in done]
    if missing:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += [f"{name}={_quoted(updates[name])}\n" for name in missing]
    _atomic_write(path, "".join(lines))
    return changed


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, temp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def reload_runtime_settings(ctx: CliContext, path: Path) -> None:
    """Reload ``.env`` values into the running CLI session and re-wire optional services."""
    fresh = Settings(_env_file=path)  # type: ignore[call-arg]
    for name in type(fresh).model_fields:
        setattr(ctx.settings, name, getattr(fresh, name))
    if ctx.targets is not None:
        ctx.targets.reload_defaults()
    # Re-wire local copies / preview / app sessions if toggled on or off
    from gtaf_factory.cli.bootstrap import _wire_local_copies
    from gtaf_factory.cli.self_improve_ui import start_evaluation_worker

    ctx.local_copies = None
    ctx.local_copy_off_reason = None
    ctx.shot_worker_factory = None
    ctx.app_sessions_factory = None
    _wire_local_copies(ctx)
    start_evaluation_worker(ctx)


__all__ = [
    "EDITABLE",
    "EnvFileError",
    "EnvKey",
    "apply",
    "describe",
    "editable",
    "effective_bool",
    "effective_value",
    "is_git_ignored",
    "keys_in_category",
    "read_values",
    "reload_runtime_settings",
]
