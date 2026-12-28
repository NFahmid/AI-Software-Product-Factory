"""The delivery half's side of local copies: prepare the copy, follow each pushed iteration.

``DeliveryRunner`` creates one tracker per drive, after the push confirmation, and calls it at three
moments: ``start`` (the copy is cloned or brought to the base branch head), ``on_engineering`` (an
engineering run finished and pushed: its commit is fetched into the copy) and ``close`` (the lock is
released). Each outcome becomes one muted line above the live view.

Nothing here can fail the workflow: the service never raises from ``prepare`` / ``sync_iteration``,
and every method of the tracker swallows what is left (an interrupt excepted, so Ctrl+C still
stops the run). The tracker never discards a person's edits without being told to.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from rich.text import Text

from gtaf_factory.cli.app_sessions import app_on_commit, start_app, stop_app
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.shots import queue_shots
from gtaf_factory.cli.stages import engineering_run
from gtaf_factory.cli.ui.delivery_view import DeliveryView
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.viewer import offer_viewer_once
from gtaf_factory.orchestrator.local_copies.app_session import SessionState, SessionStatus
from gtaf_factory.orchestrator.local_copies.models import (
    CopyIdentity,
    LocalCopyUnavailableError,
    PrepareOutcome,
    PrepareStatus,
    SyncOutcome,
    SyncStatus,
)
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService

GOES_ON = "The workflow goes on without it."
KEEP = "keep"
DISCARD = "discard"


def display_path(path: Any) -> str:
    """The copy's folder as the person will look for it: relative to the working directory when
    it is inside, else absolute."""
    try:
        return str(Path(path).resolve().relative_to(Path.cwd().resolve()))
    except (ValueError, OSError):
        return str(path)


class LocalCopyTracker:
    def __init__(
        self,
        ctx: CliContext,
        service: LocalCopyService,
        workflow_id: uuid.UUID,
        gitlab: Any,
        view: DeliveryView,
    ) -> None:
        self._ctx = ctx
        self._service = service
        self._workflow_id = workflow_id
        self._gitlab = gitlab
        self._view = view
        self.path: str | None = None
        #: True once the copy is ready; until then (and after a failure) nothing is synced.
        self.active = False
        self._project_path: str | None = None
        self._app_lines: set[SessionState] = set()

    # ----- output -----------------------------------------------------------------------------

    def _say(self, text: str, style: str = "muted") -> None:
        self._view.announce(Text(text, style=style))

    # ----- start ------------------------------------------------------------------------------

    def _identity(self, db: Any) -> CopyIdentity:
        verification = self._gitlab.verify_repository(str(self._workflow_id))
        url, connection = "local", None
        targets = self._ctx.targets
        if targets is not None:
            target = targets.target_of_workflow(db, self._workflow_id)
            url, connection = target.gitlab_url, target.connection_id
        return CopyIdentity(
            gitlab_url=url,
            project_path=verification.path_with_namespace,
            base_branch=verification.base_branch,
            repo_connection_id=connection,
        )

    def start(self) -> None:
        """Prepare the copy. Never raises (but lets Ctrl+C through)."""
        try:
            if not self._service.enabled:
                return
            self._say("Local copy: preparing (the first time this clones the repository)...")
            with self._ctx.session() as db:
                identity = self._identity(db)
            self._project_path = identity.project_path
            outcome = self._service.prepare(self._workflow_id, identity, self._gitlab)
            if outcome.status is PrepareStatus.NEEDS_DECISION:
                outcome = self._ask_about_edits(outcome)
            self._report_prepare(outcome)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - fail open
            self._say(
                f"Local copy unavailable: {_one_line(exc)}. The workflow goes on without it.",
                "warn",
            )

    def _report_prepare(self, outcome: PrepareOutcome) -> None:
        if outcome.status is PrepareStatus.READY:
            self.active = True
            self.path = display_path(outcome.path)
            what = "cloned" if outcome.created else "updated"
            head = (outcome.head_sha or "")[:7]
            self._say(f"Local copy {what}: {self.path} (base {head})")
            for warning in outcome.warnings:
                self._say(f"Local copy: {warning}", "warn")
            self._start_app(outcome)
        elif outcome.status is PrepareStatus.BUSY:
            self._say(
                f"Local copy skipped: {outcome.reason}. The workflow goes on without it.", "warn"
            )
        elif outcome.status is PrepareStatus.FAILED:
            self._say(
                f"Local copy unavailable: {outcome.reason}. The workflow goes on without it.",
                "warn",
            )
        elif outcome.status is PrepareStatus.NEEDS_DECISION:
            self._say("Local copy not synced this run: your edits were kept.", "warn")

    def _ask_about_edits(self, outcome: PrepareOutcome) -> PrepareOutcome:
        """The person edited files in the copy: keep them (and skip syncing) or discard them."""
        ctx = self._ctx
        files = outcome.edited_files
        listing = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
        self._say(
            f"Local copy: you edited {len(files)} file(s) in {display_path(outcome.path)}: "
            f"{listing}",
            "warn",
        )
        choice = KEEP
        if ctx.prompter.interactive:
            options = [
                Option(KEEP, "Keep my edits and skip the local copy for this run", "recommended"),
                Option(
                    DISCARD,
                    "Discard my edits",
                    "restores the edited files and removes files git does not know in that folder",
                ),
            ]
            try:
                choice = ctx.prompter.select("The local copy has your edits", options)
            except (KeyboardInterrupt, EOFError):
                choice = KEEP  # no answer is never "discard"
            if choice.startswith("/"):
                choice = KEEP
        if choice == DISCARD:
            return self._service.discard_edits_and_refresh(self._workflow_id, self._gitlab)
        self._service.keep_edits(self._workflow_id)
        return outcome

    # ----- the running app --------------------------------------------------------------------

    def _start_app(self, outcome: PrepareOutcome) -> None:
        """Start the project's app in the background (needs a ``preview:`` section and the
        feature on); the person sees one line when it runs, and one when it cannot."""
        why_not = start_app(
            self._ctx, self._workflow_id, outcome.path, self._project_path, self._app_changed
        )
        if why_not:
            self._say(f"App not started: {why_not}.", "muted")
        elif self._ctx.app_sessions is not None and self._ctx.app_sessions.status(
            self._workflow_id
        ):
            self._say("App: starting in the background (the first time installs dependencies)...")

    def _app_changed(self, status: SessionStatus) -> None:
        """A state change of the app (called from its thread): say the ones worth a line."""
        if status.state not in {SessionState.RUNNING, SessionState.FAILED, SessionState.STOPPED}:
            return
        if status.state in self._app_lines and status.state is not SessionState.RUNNING:
            return
        self._app_lines.add(status.state)
        style = "warn" if status.state is SessionState.FAILED else "muted"
        self._say(status.line(), style)

    # ----- after each engineering run ---------------------------------------------------------

    def on_engineering(self, iteration: int | None) -> None:
        """An engineering run finished: fetch its pushed commit into the copy. Never raises."""
        try:
            if not self.active:
                return
            with self._ctx.session() as db:
                run = engineering_run(db, self._workflow_id, iteration)
            if run is None:
                return
            outcome = self._service.sync_iteration(self._workflow_id, run, self._gitlab)
            self._report_sync(outcome, pushed=bool(run.get("pushed")))
            if outcome.status is SyncStatus.SYNCED:
                if outcome.checked_out:
                    app_on_commit(self._ctx, self._workflow_id)  # a new dependency: reinstall
                # The first iteration is on the page: open it once (interactive sessions only).
                offer_viewer_once(self._ctx, self._workflow_id)
                if outcome.iteration is not None:
                    queue_shots(self._ctx, self._workflow_id, outcome.iteration)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - fail open
            self._say(f"Local copy not synced: {_one_line(exc)}.", "warn")

    def _report_sync(self, outcome: SyncOutcome, *, pushed: bool) -> None:
        if outcome.status is SyncStatus.SYNCED:
            sha = (outcome.commit_sha or "")[:7]
            where = display_path(outcome.path)
            line = f"Local copy: iteration {outcome.iteration} ({sha}) "
            line += f"checked out in {where}" if outcome.checked_out else f"saved in {where}"
            self._say(line)
            if outcome.reason:
                self._say(f"Local copy: {outcome.reason}", "warn")
        elif outcome.status is SyncStatus.FAILED:
            self._say(f"Local copy not synced: {outcome.reason}.", "warn")
        elif pushed and outcome.reason:
            self._say(f"Local copy not synced: {outcome.reason}.", "muted")

    # ----- end --------------------------------------------------------------------------------

    def close(self) -> None:
        stop_app(self._ctx, self._workflow_id)  # while the lock is still held
        try:
            self._service.close(self._workflow_id)
        except Exception:  # noqa: BLE001 - releasing a lock must not fail a finished run
            pass


def _one_line(exc: BaseException) -> str:
    if isinstance(exc, LocalCopyUnavailableError):
        return str(exc)
    text = " ".join(str(exc).split())
    return f"{type(exc).__name__}: {text[:160]}" if text else type(exc).__name__


__all__ = ["DISCARD", "KEEP", "LocalCopyTracker", "display_path"]
