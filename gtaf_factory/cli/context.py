"""Everything a screen needs, in one object, built once at start-up.

The collaborators are injectable so tests run the real screens against a scripted prompter, a fake
language model and a rolled-back database session; ``build_context`` wires the real ones.
"""

from __future__ import annotations

import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from rich.console import Console
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from gtaf_factory.cli.format import Glyphs, glyphs_for
from gtaf_factory.cli.identity import ActorResolution
from gtaf_factory.cli.settings import CONFIG_DESIGN_APPROVAL, CliOptions, write_config
from gtaf_factory.cli.target import SessionTargets
from gtaf_factory.cli.ui.prompts import Prompter
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.engineering.delivery import DeliveryStack
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService
from gtaf_factory.orchestrator.repo_connections.models import RepoTarget
from gtaf_factory.orchestrator.repo_profile.service import RepoProfileService
from gtaf_factory.policy_engine import PolicyEngine

SessionFactory = Callable[[], AbstractContextManager[Session]]
DB_CHECK_TIMEOUT_SECONDS = 3
CONNECT_TIMEOUT_SECONDS = 5


@dataclass
class CliContext:
    options: CliOptions
    console: Console
    prompter: Prompter
    actor: ActorResolution
    session: SessionFactory
    llm_factory: Callable[[], LLMProvider]
    reviewer_llm_factory: Callable[[], LLMProvider]
    policy_factory: Callable[[], PolicyEngine]
    checkpointer: BaseCheckpointSaver
    db_check: Callable[[], bool]
    #: Validates the configuration an LLM stage needs; raises ``ConfigurationInvalid`` naming the
    #: settings to fix. Called before a stage starts, never at start-up (so a missing key does not
    #: stop you from reading costs or traces).
    config_check: Callable[[], object] = lambda: []
    #: The same for the delivery half (GitLab, the allow-list, the sandbox image).
    delivery_config_check: Callable[[], object] = lambda: []
    #: A separate session for the watcher thread (a session is not shared across threads);
    #: None turns the live database watching off.
    poll_session: SessionFactory | None = None
    zone: tzinfo | None = None
    settings: Settings = field(default_factory=lambda: app_settings)
    glyphs: Glyphs = field(default_factory=lambda: glyphs_for("utf-8"))
    config_dir: Path = field(default_factory=Path)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    #: Builds the Engineering / CI / Review / Draft MR collaborators (``gtaf_factory.cli.delivery``); None in
    #: tests that do not reach the delivery half.
    delivery_factory: Callable[..., DeliveryStack] | None = None
    #: Builds the repo profile step that runs before the PM Agent (``(db, llm_factory) -> service``
    #: or ``None`` when it cannot run); None in tests, which then never profile or touch GitLab.
    repo_profile_factory: (
        Callable[[Session, Callable[[], LLMProvider]], RepoProfileService | None] | None
    ) = None
    #: Which repository this session works on and with which credentials (``gtaf_factory.cli.target``);
    #: None in tests that never leave the ``.env`` repository.
    targets: SessionTargets | None = None
    #: Builds a language model from given settings (a connection's own key); None: ``llm_factory``.
    llm_for: Callable[[Settings], LLMProvider] | None = None
    #: Builds the model that reads images, from given settings (a connection's own key); None in
    #: tests that describe no image.
    vision_llm_for: Callable[[Settings], LLMProvider] | None = None
    #: Builds the local copy service (``gtaf_factory.orchestrator.local_copies``); None when the feature is off,
    #: its folder is not safe to use (``bootstrap`` says why), or in tests, which then never
    #: touch a local copy. The delivery half behaves exactly as it did before without it.
    local_copies: Callable[[], LocalCopyService] | None = None
    #: Why local copies are off although they are enabled (``bootstrap``); shown in Settings / info.
    local_copy_off_reason: str | None = None
    #: Builds the review viewer's server (``gtaf_factory.factory_common.review_viewer``); None in tests and when
    #: the session cannot serve one. ``gtaf_factory.cli.viewer`` starts it on first use and stops it on exit.
    viewer_factory: Callable[[], Any] | None = None
    #: The running viewer, once started.
    viewer: Any = None
    #: Builds the background worker that takes before/after screenshots
    #: (``gtaf_factory.cli.local_copy_worker``); None when local copies or the preview are off.
    shot_worker_factory: Callable[[], Any] | None = None
    #: The running worker, once created (stopped when the CLI exits).
    shot_worker: Any = None
    #: Builds the running-app sessions (``gtaf_factory.cli.app_sessions``); None when the feature is off or its
    #: start-up check failed. Created on first use; stopped when the CLI exits.
    app_sessions_factory: Callable[[], Any] | None = None
    app_sessions: Any = None
    #: Workflows for which the "screenshots are taken in the background" line was shown.
    shots_announced: set[uuid.UUID] = field(default_factory=set)
    #: Opens a URL in the default browser (replaced in tests).
    open_url: Callable[[str], bool] = lambda url: False
    #: Workflows whose viewer page was already opened in this session.
    viewer_opened: set[uuid.UUID] = field(default_factory=set)
    #: The workflow the person is working on, for ``/viewer`` without an argument.
    current_workflow: uuid.UUID | None = None
    #: Whether a person must approve the Design Agent's output before implementation starts.
    #: Saved in the config file, so it is the same the next time the CLI starts.
    design_approval: bool = False
    screens_cleared: int = 0
    #: Who answers the workflow's questions (``gtaf_factory.cli.deciders``); None: a person at the
    #: menu (``CliDecider``). Full automation sets its own.
    gate_decider: Any = None
    #: Checked before every step of a workflow: True stops the loop there (the workflow stays
    #: resumable). Full automation stops this way when it is switched off or the service stops.
    stop_requested: Callable[[], bool] = lambda: False

    @property
    def decider(self) -> Any:
        """The ``GateDecider`` in use: ``gate_decider``, else a person (``CliDecider``)."""
        if self.gate_decider is None:
            from gtaf_factory.cli.deciders import CliDecider

            self.gate_decider = CliDecider()
        return self.gate_decider

    @property
    def repo_scope(self) -> RepoTarget | None:
        """The repository whose workflows this session lists and resumes; None: all of them."""
        return self.targets.target if self.targets is not None else None

    def clear_screen(self) -> None:
        """Start a screen with a clean terminal.

        Called when the person moves to another screen or menu, so the output of the one they left
        does not pile up. Only a real terminal is cleared: ``--plain``, a pipe or a log file keep
        everything (Rich writes nothing for a clear on a non-terminal). ``screens_cleared`` counts
        the calls so tests can see where the screens change.
        """
        self.screens_cleared += 1
        if not self.plain:
            self.console.clear()

    def enable_push(self) -> None:
        """Allow pushing to the real remote for the rest of this session (what ``--allow-push``
        does at start-up). Only ever called after the person said yes to a question that named
        the project and branch (``gtaf_factory.cli.delivery``, ``gtaf_factory.cli.screens.info``)."""
        self.options = replace(self.options, allow_push=True, local_fixture=False)

    def disable_push(self) -> None:
        self.options = replace(self.options, allow_push=False)

    def set_debug(self, enabled: bool) -> None:
        """Toggle full error details and tracebacks for this session."""
        import logging

        self.options = replace(self.options, debug=enabled)
        logging.disable(logging.NOTSET if enabled else logging.CRITICAL)

    def set_local_fixture(self, enabled: bool) -> None:
        """Switch local bare-repository fixture mode (mutually exclusive with live push)."""
        if enabled:
            self.options = replace(self.options, local_fixture=True, allow_push=False)
        else:
            self.options = replace(self.options, local_fixture=False)

    def set_run_app(self, enabled: bool) -> None:
        """Toggle automatic sandbox app preview during workflow runs."""
        self.options = replace(self.options, run_app=enabled)

    def set_cleanup_policy(self, *, discard_version: bool, delete_local_copy: bool) -> None:
        """Set what happens to a workflow's local copy/version when the run finishes."""
        self.options = replace(
            self.options,
            discard_version=discard_version,
            delete_local_copy=delete_local_copy,
        )

    def set_actor(self, actor_id: str) -> None:
        """Validate, update, and persist the recorded human actor identity."""
        from gtaf_factory.cli.identity import SOURCE_CONFIG, check_actor

        checked = check_actor(actor_id)
        self.actor = ActorResolution(checked, SOURCE_CONFIG)
        try:
            write_config(self.config_dir, {"actor_id": checked})
        except OSError:
            pass

    def set_design_approval(self, enabled: bool) -> None:
        """Turn the design gate on or off and remember the choice. The file only stores the
        switch; an unwritable config directory leaves it on for this session only."""
        self.design_approval = enabled
        try:
            write_config(self.config_dir, {CONFIG_DESIGN_APPROVAL: "on" if enabled else "off"})
        except OSError:
            pass

    @property
    def plain(self) -> bool:
        return self.options.plain


@lru_cache(maxsize=1)
def _engine() -> Engine:
    """The CLI's own engine: like ``gtaf_factory.database.session.engine`` but with a bounded connect.

    Without a timeout a connect can sit for a long time when ``localhost`` resolves to an address
    nothing listens on (IPv6 ``::1`` while Docker publishes only on 127.0.0.1) before it falls
    back; the screen would look frozen. With one, the fallback comes after a few seconds.
    """
    return create_engine(
        app_settings.database_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )


@contextmanager
def default_session() -> Iterator[Session]:
    db = sessionmaker(bind=_engine(), autoflush=False, autocommit=False)()
    try:
        yield db
    finally:
        db.close()


def database_reachable() -> bool:
    """``SELECT 1`` on a throw-away connection with a short timeout: never blocks the UI."""
    engine = create_engine(
        app_settings.database_url,
        poolclass=NullPool,
        connect_args={"connect_timeout": DB_CHECK_TIMEOUT_SECONDS},
    )
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 - any failure to connect means "not reachable"
        return False
    finally:
        engine.dispose()


def console_encoding(console: Console) -> str | None:
    return getattr(console, "encoding", None) or getattr(sys.stdout, "encoding", None)
