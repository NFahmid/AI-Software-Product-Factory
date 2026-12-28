"""What the start-up header shows, gathered from the existing settings. Nothing is called remotely.

GitLab is not contacted: the target project and the base-branch override come from settings, and
when no override is set the base branch is the project's default, which is only known at run time.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from gtaf_factory.cli import __version__
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.queries import WAITING_ON_HUMAN, waiting_counts
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.home import source_root
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.costs import UsageReport, UsageReportService

ROOT = source_root() or Path.cwd()
GIT_TIMEOUT_SECONDS = 2.0
UNKNOWN = "unknown"


@dataclass(frozen=True)
class StartupInfo:
    version: str
    database_ok: bool
    llm_provider: str
    pm_model: str
    design_model: str
    reviewer_model: str
    opencode_model: str
    target_project: str
    base_branch: str
    bot_branch_prefix: str
    push_mode: str
    factory_branch: str | None
    actor_id: str
    actor_source: str
    usage: UsageReport | None  # None when the database could not be read
    timezone: str
    waiting: dict[WorkflowState, int] = field(default_factory=dict)


def factory_git_branch(timeout: float = GIT_TIMEOUT_SECONDS) -> str | None:
    """The factory repository's own current branch, or None when it is not a git checkout."""
    try:
        done = subprocess.run(  # noqa: S603, S607 - fixed argument list, no shell
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    branch = done.stdout.strip()
    return branch if done.returncode == 0 and branch else None


def collect_startup_info(ctx: CliContext) -> StartupInfo:
    settings = ctx.settings
    try:
        gitlab = GitLabSettings()
        target = gitlab.gitlab_target_project.strip() or "not set"
        base = gitlab.base_branch_override or "project default (resolved at run time)"
    except Exception:  # noqa: BLE001 - a bad GitLab setting must not stop the header
        target, base = "not configured", UNKNOWN
    if ctx.targets is not None and not ctx.targets.target.is_default:
        chosen = ctx.targets.target
        target = f"{chosen.project_path} ({chosen.label})"
        base = chosen.base_branch
    if ctx.options.local_fixture:
        target, base = "local fixture repository", "main"

    try:
        prefix = ctx.policy_factory().branch_prefix
    except Exception:  # noqa: BLE001 - the policy failing to load is shown, not fatal here
        prefix = UNKNOWN

    database_ok = ctx.db_check()
    usage: UsageReport | None = None
    waiting: dict[WorkflowState, int] = {}
    if database_ok:
        try:
            with ctx.session() as db:
                usage = UsageReportService(db, ctx.zone, clock=ctx.clock).report()
                waiting = waiting_counts(db, ctx.repo_scope)
        except Exception:  # noqa: BLE001 - the header degrades, it does not fail
            usage, waiting = None, {s: 0 for s in WAITING_ON_HUMAN}

    return StartupInfo(
        version=__version__,
        database_ok=database_ok,
        llm_provider=settings.llm_provider,
        pm_model=settings.llm_model,
        design_model=settings.llm_model,
        reviewer_model=settings.reviewer_llm_model,
        opencode_model=settings.opencode_model,
        target_project=target,
        base_branch=base,
        bot_branch_prefix=prefix,
        push_mode=ctx.options.push_mode,
        factory_branch=factory_git_branch(),
        actor_id=ctx.actor.actor_id,
        actor_source=ctx.actor.source,
        usage=usage,
        timezone=usage.timezone if usage is not None else UNKNOWN,
        waiting=waiting,
    )
