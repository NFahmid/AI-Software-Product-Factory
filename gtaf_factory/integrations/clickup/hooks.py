"""Tell ClickUp about a workflow after the database has committed a change to it.

One hook covers every way a workflow changes (the CLI, the API, the engineering steps, resume):
when a database session commits rows that belong to a workflow (the workflow itself, an approval,
an artefact or an audit event), that workflow is queued for a sync. Nothing here runs inside the
workflow's transaction and nothing here can fail a workflow:

* the queue is worked by one background thread, so ClickUp calls never block the factory;
* changes to the same workflow within a few seconds become one sync (the task is re-rendered from
  the database each time, so nothing is lost by merging them);
* every error is logged and swallowed; a failed sync is retried after the next change to that
  workflow, and with ``factory clickup sync``;
* when ClickUp is not configured, ``install`` does nothing at all (no listener, no thread).

This module imports no models at import time, so ``database.session`` can load it without a cycle.
"""

from __future__ import annotations

import atexit
import os
import threading
import time
import uuid
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.integrations.clickup.config import ClickUpSettings, load_settings

logger = get_logger("factory.clickup")

#: Set to any value to switch the integration off for this process (tests set it).
ENV_KILL_SWITCH = "FACTORY_DISABLE_CLICKUP"
#: Tables whose rows carry a ``workflow_id`` and whose change means the workflow moved on.
WATCHED_TABLES = frozenset({"workflows", "approvals", "artefacts", "audit_events"})
PENDING_KEY = "clickup_pending_workflows"
DEBOUNCE_SECONDS = 3.0
RETRY_SECONDS = 30.0
MAX_ATTEMPTS = 3
EXIT_FLUSH_SECONDS = 20.0

_installed = False
_settings: ClickUpSettings | None = None
_dispatcher: Dispatcher | None = None


def disabled_by_environment() -> bool:
    return bool(os.environ.get(ENV_KILL_SWITCH, "").strip())


def install_if_enabled(session_factory: Any = None) -> bool:
    """Attach the hook when ClickUp is configured. Returns whether it did.

    The listeners go on SQLAlchemy's ``Session`` class, not on one ``sessionmaker``: the CLI builds
    its own sessions (``cli/context.py``), and a listener on ``SessionLocal`` alone would never see
    them. ``session_factory`` is accepted only so callers can say what they are installing for.
    """
    global _installed, _settings
    if _installed or disabled_by_environment():
        return False
    try:
        settings = load_settings()
    except Exception as exc:  # noqa: BLE001 - a bad value must not stop the factory starting
        logger.warning("ClickUp settings are invalid, ClickUp sync is off: %s", type(exc).__name__)
        return False
    if not settings.enabled:
        return False
    _settings = settings  # kept: the worker must not re-read a cwd-relative .env later
    event.listen(Session, "after_flush", _collect)
    event.listen(Session, "after_commit", _queue)
    event.listen(Session, "after_rollback", _forget)
    _installed = True
    logger.info("ClickUp sync is on")
    return True


# ----- session events --------------------------------------------------------------------------


def _collect(session: Any, flush_context: Any) -> None:
    pending: set[uuid.UUID] = session.info.setdefault(PENDING_KEY, set())
    for obj in (*session.new, *session.dirty):
        if getattr(obj, "__tablename__", None) in WATCHED_TABLES:
            workflow_id = getattr(obj, "workflow_id", None)
            if isinstance(workflow_id, uuid.UUID):
                pending.add(workflow_id)


def _in_savepoint(session: Any) -> bool:
    """SQLAlchemy fires commit/rollback events for savepoints too; only the outermost counts."""
    check = getattr(session, "in_nested_transaction", None)
    return bool(check()) if callable(check) else False


def _queue(session: Any) -> None:
    if _in_savepoint(session):  # not committed yet: the worker would read the old state
        return
    pending = session.info.pop(PENDING_KEY, None)
    if not pending:
        return
    dispatcher = _get_dispatcher()
    for workflow_id in pending:
        dispatcher.submit(workflow_id)


def _forget(session: Any) -> None:
    if _in_savepoint(session):  # keep what the outer transaction already collected
        return
    session.info.pop(PENDING_KEY, None)


# ----- the background worker -------------------------------------------------------------------


class Dispatcher:
    """A queue of workflow ids worked by one thread. ``work`` is injected so tests need no thread."""

    def __init__(
        self, work: Any, *, debounce: float = DEBOUNCE_SECONDS, clock: Any = time.monotonic
    ):
        self._work = work
        self._debounce = debounce
        self._clock = clock
        self._due: dict[uuid.UUID, float] = {}
        self._attempts: dict[uuid.UUID, int] = {}
        self._busy = False
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stop = False

    def submit(self, workflow_id: uuid.UUID) -> None:
        with self._cond:
            self._due[workflow_id] = self._clock() + self._debounce
            self._attempts.pop(workflow_id, None)
            self._ensure_thread()
            self._cond.notify_all()

    def run_pending(self, *, ignore_debounce: bool = False) -> int:
        """Work every queued workflow that is due now (all of them with ``ignore_debounce``)."""
        done = 0
        while True:
            with self._cond:
                now = self._clock()
                ready = [w for w, due in self._due.items() if ignore_debounce or due <= now]
                if not ready:
                    return done
                workflow_id = ready[0]
                self._due.pop(workflow_id)
                self._busy = True
            try:
                self._work(workflow_id)
                self._attempts.pop(workflow_id, None)
            except Exception as exc:  # noqa: BLE001 - never let ClickUp break the factory
                self._failed(workflow_id, exc)
            finally:
                with self._cond:
                    self._busy = False
                    self._cond.notify_all()
            done += 1

    def flush(self, timeout: float) -> None:
        """Work what is queued now, then wait (up to ``timeout``) for anything still running."""
        deadline = self._clock() + timeout
        self.run_pending(ignore_debounce=True)
        with self._cond:
            while self._busy and self._clock() < deadline:
                self._cond.wait(0.2)

    def idle(self) -> bool:
        with self._cond:
            return not self._due and not self._busy

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    # -- internals --

    def _failed(self, workflow_id: uuid.UUID, exc: Exception) -> None:
        attempts = self._attempts.get(workflow_id, 0) + 1
        self._attempts[workflow_id] = attempts
        logger.warning("ClickUp sync of a workflow failed (try %d): %s", attempts, exc)
        if attempts < MAX_ATTEMPTS:
            with self._cond:
                self._due.setdefault(workflow_id, self._clock() + RETRY_SECONDS)

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="clickup-sync", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            with self._cond:
                if self._stop:
                    return
                if not self._due:
                    self._cond.wait(5.0)
                    continue
                wait = min(self._due.values()) - self._clock()
                if wait > 0:
                    self._cond.wait(min(wait, 5.0))
                    continue
            self.run_pending()


def _get_dispatcher() -> Dispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = Dispatcher(_sync_one)
        atexit.register(_flush_at_exit)
    return _dispatcher


def _flush_at_exit() -> None:
    if _dispatcher is not None:
        try:
            _dispatcher.flush(EXIT_FLUSH_SECONDS)
        except Exception:  # noqa: BLE001
            pass


def sync_workflow_now(workflow_id: uuid.UUID, settings: ClickUpSettings | None = None) -> Any:
    """Sync one workflow right now, in this thread (the ``factory clickup sync`` command).

    Raises on a ClickUp error, unlike the background path.
    """
    from gtaf_factory.database.session import SessionLocal
    from gtaf_factory.integrations.clickup.client import ClickUpClient
    from gtaf_factory.integrations.clickup.service import ClickUpSync

    config = settings or load_settings()
    client = ClickUpClient(config)
    try:
        with SessionLocal() as db:
            return ClickUpSync(config, client).sync(db, workflow_id)
    finally:
        client.close()


_shared_sync: Any = None
_shared_client: Any = None


def _sync_one(workflow_id: uuid.UUID) -> None:
    """The background worker's job: sync one workflow with a long-lived client."""
    global _shared_sync, _shared_client
    from gtaf_factory.database.session import SessionLocal
    from gtaf_factory.integrations.clickup.client import ClickUpClient
    from gtaf_factory.integrations.clickup.service import ClickUpSync

    if _shared_sync is None:
        config = _settings or load_settings()
        _shared_client = ClickUpClient(config)
        _shared_sync = ClickUpSync(config, _shared_client)
    with SessionLocal() as db:
        _shared_sync.sync(db, workflow_id)
