"""The running app from the CLI: one ``AppSession`` per workflow, started in the background.

``AppSessions`` owns the sessions of this CLI process. ``start_app`` is called by the local copy
tracker when a copy is ready (the app starts while the agents work, so the person can click through
it); ``stop_app`` when the delivery half ends; ``stop_all_apps`` when the CLI exits. A session that
cannot start is one line, never a failed workflow. The menu's *Run this version* runs a session in
the foreground (``run_blocking``) while holding the copy's lock.

The factory builds ``AppSessions`` on first use (``ctx.app_sessions_factory``), after the start-up
check (``gtaf_factory.sandbox.session_check``) found the gateway image and the two networks; when that check
fails the feature stays off and says why once.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.text import Text

from gtaf_factory.cli.context import CliContext
from gtaf_factory.orchestrator.local_copies.app_session import (
    AppSession,
    SessionRunner,
    SessionState,
    SessionStatus,
    unsafe_leftovers,
)
from gtaf_factory.orchestrator.local_copies.lock import CopyBusyError, CopyLock
from gtaf_factory.sandbox.reaper import reap_preview_sessions
from gtaf_factory.validation_engine.config import PreviewConfig


@dataclass
class AppSessions:
    runner: SessionRunner
    cli: Any  # the DockerCli the runner uses (for the orphan sweep)
    image: str
    root: Path  # the local copy root
    preview_config_for: Callable[[str], PreviewConfig | None]
    quarantine: Callable[[str, str], None]  # (copy folder, reason)
    sessions: dict[uuid.UUID, AppSession] = field(default_factory=dict)
    _locks: dict[uuid.UUID, CopyLock] = field(default_factory=dict)

    # ----- orphans ----------------------------------------------------------------------------

    def copy_is_free(self, folder: str) -> bool:
        """True when no CLI holds the copy's lock: the session that started a container is gone."""
        if "/" in folder or "\\" in folder or folder.startswith("."):
            return False
        lock_file = self.root / folder / ".lock"
        if not lock_file.parent.is_dir():
            return True  # the copy is gone; nothing can be using it
        probe = CopyLock(lock_file)
        try:
            probe.acquire({"action": "sweep"})
        except CopyBusyError:
            return False
        probe.release()
        return True

    def sweep(self, only_copy: str | None = None) -> list[str]:
        """Remove the session containers of copies no live CLI holds (a crashed earlier run), then
        check those copies the way a normal stop would have."""
        return reap_preview_sessions(
            self.cli, self.copy_is_free, only_copy=only_copy, on_reaped=self._check_reaped
        )

    def _check_reaped(self, folder: str) -> None:
        """A session died without its end-of-session check: look for what an untrusted dev server
        could have left (links out of the folder, device files) and quarantine the copy."""
        repo = self.root / folder / "repo"
        if not (repo / ".git").is_dir():
            return
        reason = unsafe_leftovers(repo)
        if reason:
            self.quarantine(folder, f"after a crashed session: {reason}")

    # ----- sessions ---------------------------------------------------------------------------

    def _new(
        self,
        workflow_id: uuid.UUID,
        copy_path: Path,
        config: PreviewConfig,
        on_change: Callable[[SessionStatus], None] | None,
    ) -> AppSession:
        session = AppSession(
            runner=self.runner,
            image=self.image,
            config=config,
            repo=copy_path / "repo",
            state_dir=copy_path / ".private",
            workflow_id=str(workflow_id),
            on_quarantine=lambda reason: self.quarantine(copy_path.name, reason),
            on_change=on_change,
        )
        self.sessions[workflow_id] = session
        return session

    def start(
        self,
        workflow_id: uuid.UUID,
        copy_path: Path,
        project_path: str,
        on_change: Callable[[SessionStatus], None] | None = None,
    ) -> str | None:
        """Start the app in the background. ``None``: it is starting, else why it will not."""
        if workflow_id in self.sessions and self.sessions[workflow_id].status.active:
            return None
        config = self.preview_config_for(project_path)
        if config is None:
            return "the project has no preview: section in its validation config"
        try:
            self.sweep(only_copy=copy_path.name)
        except Exception:  # noqa: BLE001 - a failed sweep never blocks a start
            pass
        session = self._new(workflow_id, copy_path, config, on_change)
        threading.Thread(target=session.start, name="app-session-start", daemon=True).start()
        return None

    def status(self, workflow_id: uuid.UUID) -> SessionStatus | None:
        session = self.sessions.get(workflow_id)
        return session.status if session is not None else None

    def on_commit(self, workflow_id: uuid.UUID) -> None:
        session = self.sessions.get(workflow_id)
        if session is not None:
            session.on_commit(None)

    def stop(self, workflow_id: uuid.UUID, reason: str | None = None) -> None:
        session = self.sessions.get(workflow_id)
        if session is not None:
            session.stop(reason)

    def stop_all(self) -> None:
        for workflow_id in list(self.sessions):
            try:
                self.stop(workflow_id, "the CLI exited")
            except Exception:  # noqa: BLE001 - shutting down must not fail
                pass

    def run_blocking(
        self,
        workflow_id: uuid.UUID,
        copy_path: Path,
        project_path: str,
        on_change: Callable[[SessionStatus], None] | None = None,
    ) -> AppSession | str:
        """Start the app and wait until it runs or fails, holding the copy's lock for as long as
        the session lives (released by ``release_blocking``). Returns the session, or the reason
        it could not start."""
        config = self.preview_config_for(project_path)
        if config is None:
            return "the project has no preview: section in its validation config"
        lock = CopyLock(copy_path / ".lock")
        try:
            lock.acquire({"workflow_id": str(workflow_id), "action": "run version"})
        except CopyBusyError as busy:
            return str(busy)
        try:
            self.sweep(only_copy=copy_path.name)
        except Exception:  # noqa: BLE001
            pass
        session = self._new(workflow_id, copy_path, config, on_change)
        self._locks[workflow_id] = lock
        status = session.start()
        if status.state is not SessionState.RUNNING:
            self.release_blocking(workflow_id)
            return status.reason or "the app could not start"
        return session

    def release_blocking(self, workflow_id: uuid.UUID) -> None:
        """Stop a foreground session and release its lock."""
        try:
            self.stop(workflow_id, "stopped")
        finally:
            lock = self._locks.pop(workflow_id, None)
            if lock is not None:
                lock.release()


# ----- helpers the rest of the CLI calls (all fail open) ---------------------------------------


def app_available(ctx: CliContext) -> bool:
    return ctx.app_sessions is not None or ctx.app_sessions_factory is not None


def app_sessions(ctx: CliContext) -> AppSessions | None:
    """The sessions object, built on first use; None when this session cannot run apps."""
    if ctx.app_sessions is not None:
        return ctx.app_sessions
    if ctx.app_sessions_factory is None:
        return None
    try:
        ctx.app_sessions = ctx.app_sessions_factory()
    except Exception as exc:  # noqa: BLE001 - one line; the workflow goes on
        reason = getattr(exc, "reason", None) or f"{type(exc).__name__}: {exc}"
        ctx.console.print(Text(f"The running app is not available: {reason}"[:300], style="muted"))
        ctx.app_sessions_factory = None  # do not retry (and repeat the line) for every workflow
        return None
    return ctx.app_sessions


def wants_app(ctx: CliContext) -> bool:
    """Whether to start an app for a workflow: interactive sessions, or ``--run-app``."""
    return app_available(ctx) and (ctx.prompter.interactive or ctx.options.run_app)


def start_app(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    copy_path: Path | None,
    project_path: str | None,
    on_change: Callable[[SessionStatus], None] | None = None,
) -> str | None:
    """Start the app of a workflow in the background. Returns a sentence when it is not started
    for a reason worth showing (None: started, or this is not a session that runs apps)."""
    try:
        if copy_path is None or project_path is None or not wants_app(ctx):
            return None
        sessions = app_sessions(ctx)
        if sessions is None:
            return None
        return sessions.start(workflow_id, Path(copy_path), project_path, on_change)
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001 - the app is optional
        return f"{type(exc).__name__}: {exc}"[:200]


def stop_app(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    sessions = ctx.app_sessions
    if sessions is not None:
        try:
            sessions.stop(workflow_id, "the workflow's delivery ended")
        except Exception:  # noqa: BLE001
            pass


def app_on_commit(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    sessions = ctx.app_sessions
    if sessions is not None:
        try:
            sessions.on_commit(workflow_id)
        except Exception:  # noqa: BLE001
            pass


def stop_all_apps(ctx: CliContext) -> None:
    sessions, ctx.app_sessions = ctx.app_sessions, None
    if sessions is not None:
        sessions.stop_all()


def app_status_of(ctx: CliContext, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The viewer's view of a workflow's app (None: no session)."""
    sessions = ctx.app_sessions
    status = sessions.status(workflow_id) if sessions is not None else None
    if status is None:
        return None
    return {"state": status.state.value, "url": status.url, "reason": status.reason}


__all__ = [
    "AppSessions",
    "app_available",
    "app_on_commit",
    "app_sessions",
    "app_status_of",
    "start_app",
    "stop_all_apps",
    "stop_app",
    "wants_app",
]
