"""Wiring the real collaborators: terminal, identity, database, models, policy."""

from __future__ import annotations

import os
import sys
import threading
from dataclasses import replace
from functools import lru_cache, partial
from typing import Any, TextIO

from langgraph.checkpoint.memory import InMemorySaver
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import COMMANDS
from gtaf_factory.cli.context import (
    CliContext,
    console_encoding,
    database_reachable,
    default_session,
)
from gtaf_factory.cli.format import glyphs_for
from gtaf_factory.cli.identity import ActorError, resolve_actor
from gtaf_factory.cli.settings import (
    ENV_TIMEZONE,
    CliOptions,
    InvalidTimezoneError,
    config_dir,
    design_approval_enabled,
    resolve_timezone,
)
from gtaf_factory.cli.target import SessionTargets
from gtaf_factory.cli.ui.network import show_network_events
from gtaf_factory.cli.ui.prompts import PlainPrompter, Prompter, PromptToolkitPrompter
from gtaf_factory.cli.ui.theme import is_plain, make_console
from gtaf_factory.cli.viewer import open_in_browser
from gtaf_factory.cli.wiring import (
    build_app_sessions,
    build_local_copy_service,
    build_shot_worker,
    build_viewer_server,
)
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.engineering.delivery import DeliveryStack, build_delivery_stack
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.factory_common.secret_store import default_secret_store
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.llm.factory import (
    build_llm_provider,
    build_reviewer_llm_provider,
    build_visual_review_llm_provider,
)
from gtaf_factory.orchestrator.config_check import require_valid_configuration
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.local_copies.config import check_local_copy_root
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig
from gtaf_factory.orchestrator.network import install_network_monitor
from gtaf_factory.orchestrator.repo_connections.factory import build_repo_connection_service
from gtaf_factory.orchestrator.repo_profile.factory import build_repo_profile_service
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine.loader import default_policy_dir, default_workspace_root


@lru_cache(maxsize=1)
def policy_engine() -> PolicyEngine:
    return PolicyEngine.from_directory()


def _delivery_factory(
    db: Session, progress: ProgressSink | None = None, **settings: Any
) -> DeliveryStack:
    """``settings``: ``gl`` / ``eng`` / ``app`` of the workflow's repository (``gtaf_factory.cli.target``)."""
    return build_delivery_stack(db, progress=progress, **settings)


def _session_targets() -> SessionTargets:
    """One secret store for the whole session: an in-memory fallback must outlive each screen."""
    store = default_secret_store()
    return SessionTargets(
        lambda db: build_repo_connection_service(db, store=store, policy=policy_engine()),
        base_gitlab=GitLabSettings,
        base_engineering=EngineeringSettings,
        base_app=app_settings,
    )


def _history() -> History:
    try:
        directory = config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        return FileHistory(str(directory / "history"))
    except OSError:
        return InMemoryHistory()


class StartupError(Exception):
    """The CLI cannot start; the message is for the person at the terminal."""


def build_context(
    options: CliOptions, *, stdin: TextIO | None = None, stdout: TextIO | None = None
) -> CliContext:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    plain = is_plain(options.plain, stdout) or not stdin.isatty()
    options = replace(options, plain=plain)
    console = make_console(plain=plain, file=stdout)
    glyphs = glyphs_for(console_encoding(console), plain=plain)
    # A lost connection pauses the workflow and waits for it instead of failing the stage.
    install_network_monitor()
    show_network_events(console)

    prompter: Prompter
    if plain:
        prompter = PlainPrompter(stdin, stdout)
    else:
        prompter = PromptToolkitPrompter(COMMANDS, history=_history(), unicode=glyphs.ok == "✓")

    directory = config_dir()
    try:
        zone = resolve_timezone(os.environ.get(ENV_TIMEZONE))
    except InvalidTimezoneError as exc:
        raise StartupError(str(exc)) from exc

    def ask(message: str, suggestion: str | None) -> str:
        return prompter.text(message, default=suggestion or "", commands=False)

    try:
        actor = resolve_actor(options.actor, config_directory=directory, ask=None if plain else ask)
    except ActorError as exc:
        raise StartupError(str(exc)) from exc

    ctx = CliContext(
        options=options,
        console=console,
        prompter=prompter,
        actor=actor,
        session=default_session,
        llm_factory=build_llm_provider,
        reviewer_llm_factory=build_reviewer_llm_provider,
        policy_factory=policy_engine,
        checkpointer=InMemorySaver(),
        db_check=database_reachable,
        config_check=lambda: require_valid_configuration("api"),
        delivery_config_check=lambda: require_valid_configuration("delivery"),
        poll_session=default_session,
        delivery_factory=_delivery_factory,
        # A repository whose stack the sandbox lacks goes to the stack gate, not to FAILED.
        repo_profile_factory=partial(build_repo_profile_service, stack_onboarding=True),
        targets=_session_targets(),
        llm_for=build_llm_provider,
        vision_llm_for=build_visual_review_llm_provider,
        zone=zone,
        settings=app_settings,
        glyphs=glyphs,
        config_dir=directory,
        design_approval=design_approval_enabled(directory),
    )
    _wire_local_copies(ctx)
    return ctx


def _wire_local_copies(ctx: CliContext) -> None:
    """Turn local copies on when enabled and their folder is safe to use; otherwise say why not.

    Never raises: the feature is optional, and the factory starts without it.
    """
    if ctx.options.local_fixture:
        return
    ctx.open_url = open_in_browser
    # The viewer works without local copies (it then shows the stored diffs).
    ctx.viewer_factory = lambda: build_viewer_server(
        ctx, LocalCopyConfig.from_settings(app_settings) if ctx.local_copies is not None else None
    )
    if not app_settings.local_copy_enabled:
        return
    try:
        config = LocalCopyConfig.from_settings(app_settings)
        reason = check_local_copy_root(config.root, default_workspace_root(), default_policy_dir())
    except Exception as exc:  # noqa: BLE001 - a broken setting must not stop the CLI
        reason = f"its settings could not be read ({type(exc).__name__})"
    if reason is not None:
        ctx.local_copy_off_reason = reason
        ctx.console.print(f"Local copies are off: {reason}.", style="warn", markup=False)
        return
    ctx.local_copies = lambda: build_local_copy_service(ctx, config)
    if app_settings.ui_preview_enabled:  # before/after screenshots need the preview image
        ctx.shot_worker_factory = lambda: build_shot_worker(ctx, config)
        if app_settings.local_preview_app_enabled:  # the running app needs it too (and Docker)
            ctx.app_sessions_factory = lambda: build_app_sessions(ctx, config)
            _sweep_orphaned_apps(ctx)


def _sweep_orphaned_apps(ctx: CliContext) -> None:
    """Remove the containers a crashed earlier CLI left running, in the background (a missing or
    slow Docker must not delay the start). Only copies no live CLI holds are touched."""
    from gtaf_factory.cli.app_sessions import app_sessions

    def sweep() -> None:
        try:
            sessions = app_sessions(ctx)
            if sessions is not None:
                sessions.sweep()
        except Exception:  # noqa: BLE001 - best effort
            pass

    threading.Thread(target=sweep, name="app-orphan-sweep", daemon=True).start()
