"""Queue a post-workflow evaluation when a workflow reaches a finishing state.

A twin of ``integrations/clickup/hooks.py``: listeners on SQLAlchemy's ``Session`` class see every
commit (CLI, API, resume). When a commit moves a workflow to a draft MR awaiting human review, to
FAILED, or to HUMAN_INTERVENTION_REQUIRED (escalated), a job row is written in a *separate* session
after that commit, and the CLI's background worker (if running) is woken. Nothing here runs inside
the workflow's transaction and every error is logged and swallowed.

Off unless ``SELF_IMPROVE_ENABLED`` is true; tests switch it off with the kill switch below.
This module imports no models at import time, so ``database.session`` can load it without a cycle.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger("factory.self_improve")

#: Set to any value to switch automatic evaluation off for this process (tests set it).
ENV_KILL_SWITCH = "FACTORY_DISABLE_SELF_IMPROVE"
#: Workflow states that end a run (for now) and are worth judging.
TRIGGER_STATES = frozenset({"AWAITING_HUMAN_REVIEW", "FAILED", "HUMAN_INTERVENTION_REQUIRED"})
PENDING_KEY = "self_improve_pending_workflows"

_installed = False


def disabled_by_environment() -> bool:
    return bool(os.environ.get(ENV_KILL_SWITCH, "").strip())


def install_if_enabled(session_factory: Any = None) -> bool:
    """Attach the listeners when self-improvement is on. Returns whether it did."""
    global _installed
    if _installed or disabled_by_environment():
        return False
    try:
        from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings

        settings = load_self_improve_settings()
    except Exception as exc:  # noqa: BLE001 - a bad value must not stop the factory starting
        logger.warning("Self-improvement settings are invalid, it is off: %s", type(exc).__name__)
        return False
    if not settings.self_improve_enabled:
        return False
    event.listen(Session, "after_flush", collect)
    event.listen(Session, "after_commit", queue)
    event.listen(Session, "after_rollback", forget)
    _installed = True
    return True


def uninstall() -> None:
    """Remove the listeners (tests)."""
    global _installed
    for name, fn in (("after_flush", collect), ("after_commit", queue), ("after_rollback", forget)):
        if event.contains(Session, name, fn):
            event.remove(Session, name, fn)
    _installed = False


def _state_value(state: Any) -> str:
    return str(getattr(state, "value", state) or "")


def collect(session: Any, flush_context: Any = None) -> None:
    pending: dict[uuid.UUID, str] = session.info.setdefault(PENDING_KEY, {})
    for obj in (*session.new, *session.dirty):
        if getattr(obj, "__tablename__", None) != "workflows":
            continue
        state = _state_value(getattr(obj, "current_state", None))
        if state not in TRIGGER_STATES:
            continue
        if obj not in session.new:
            try:
                history = inspect(obj).attrs.current_state.history
            except Exception:  # noqa: BLE001
                continue
            if not history.has_changes():
                continue
        workflow_id = getattr(obj, "workflow_id", None)
        if isinstance(workflow_id, uuid.UUID):
            pending[workflow_id] = state


def _in_savepoint(session: Any) -> bool:
    """True while a SAVEPOINT (not the real transaction) is committing or rolling back.

    SQLAlchemy fires ``after_commit``/``after_rollback`` for savepoints too. Acting then would
    queue a job while the outer transaction still holds the workflow row lock, and the job's
    INSERT (a foreign key to that row, on another connection) waits for this very thread: the
    workflow hangs forever. So wait for the outermost commit or rollback.
    """
    check = getattr(session, "in_nested_transaction", None)
    return bool(check()) if callable(check) else False


def queue(session: Any) -> None:
    if _in_savepoint(session):
        return
    pending: dict[uuid.UUID, str] | None = session.info.pop(PENDING_KEY, None)
    if not pending:
        return
    try:
        from gtaf_factory.database.session import SessionLocal
        from gtaf_factory.orchestrator.self_improve.worker import enqueue_evaluation, get_dispatcher

        queued = 0
        with SessionLocal() as db:
            for workflow_id, state in pending.items():
                if enqueue_evaluation(db, workflow_id, trigger_state=state) is not None:
                    queued += 1
        dispatcher = get_dispatcher()
        if queued and dispatcher is not None:
            dispatcher.wake()
    except Exception as exc:  # noqa: BLE001 - never let self-improvement break a workflow
        logger.warning("Could not queue a post-workflow evaluation: %s", exc)


def forget(session: Any) -> None:
    # A rolled-back savepoint keeps what the outer transaction already collected.
    if _in_savepoint(session):
        return
    session.info.pop(PENDING_KEY, None)
