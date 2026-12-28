"""The full-automation switch: on, off, its limits and which repositories it may work on.

Only a person turns it on (the identity is checked like every human decision), and only when at
least one repository is enabled for it and has a linked ClickUp backlog list. Turning it on opens
an ``AutomationSession`` that every automatic decision names; turning it off closes it, and the
service stops after the step it is in. The functions do not commit; the caller does.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.automation.limits import AutomationLimits, coerce, resolve
from gtaf_factory.database.models.automation import AutomationSession, AutomationState
from gtaf_factory.database.models.clickup_link import ClickUpLink
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.orchestrator.workflows.intervention import is_human_actor_id

#: ``ClickUpLink.kind`` of a repository's backlog list (``key``: the repo connection id).
KIND_INTAKE = "INTAKE"


class AutomationSwitchError(Exception):
    """The switch was not changed; the message says why and what to do."""


@dataclass(frozen=True)
class AutomationRepo:
    connection_id: uuid.UUID
    label: str
    project_path: str
    enabled: bool
    backlog_list_id: str | None
    backlog_url: str | None


def state(db: Session, *, lock: bool = False) -> AutomationState:
    """The one switch row, created (off) the first time it is read."""
    query = select(AutomationState).where(AutomationState.id == 1)
    if lock:
        query = query.with_for_update()
    row = db.execute(query).scalar_one_or_none()
    if row is None:
        row = AutomationState(id=1, enabled=False)
        db.add(row)
        db.flush()
    return row


def is_on(db: Session) -> bool:
    row = db.get(AutomationState, 1)
    return bool(row and row.enabled and row.session_id)


def active_session(db: Session) -> AutomationSession | None:
    row = db.get(AutomationState, 1)
    if row is None or not row.enabled or row.session_id is None:
        return None
    return db.get(AutomationSession, row.session_id)


def current_limits(db: Session) -> AutomationLimits:
    row = db.get(AutomationState, 1)
    return resolve(row.limits if row is not None else None)


def repos(db: Session) -> list[AutomationRepo]:
    """Every live repository connection, whether automation may work on it, and its backlog."""
    links = {
        link.key: link
        for link in db.execute(select(ClickUpLink).where(ClickUpLink.kind == KIND_INTAKE)).scalars()
    }
    rows = db.execute(
        select(RepoConnection)
        .where(RepoConnection.archived_at.is_(None))
        .order_by(RepoConnection.label)
    ).scalars()
    found = []
    for conn in rows:
        link = links.get(str(conn.connection_id))
        found.append(
            AutomationRepo(
                connection_id=conn.connection_id,
                label=conn.label,
                project_path=conn.project_path,
                enabled=bool(conn.automation_enabled),
                backlog_list_id=link.clickup_id if link else None,
                backlog_url=link.url if link else None,
            )
        )
    return found


def ready_repos(db: Session) -> list[AutomationRepo]:
    return [r for r in repos(db) if r.enabled and r.backlog_list_id]


def _require_person(actor: str) -> str:
    actor = (actor or "").strip()
    if not is_human_actor_id(actor):
        raise AutomationSwitchError(
            f"Only a person may change full automation; {actor!r} is not a person's name."
        )
    return actor


def enable(db: Session, *, actor: str) -> AutomationSession:
    """Turn full automation on, on behalf of ``actor`` (a person)."""
    actor = _require_person(actor)
    row = state(db, lock=True)
    if row.enabled and row.session_id is not None:
        session = db.get(AutomationSession, row.session_id)
        if session is not None:
            return session
    if not ready_repos(db):
        raise AutomationSwitchError(
            "No repository is ready for full automation. Enable one in the Automation screen "
            "(it needs its ClickUp backlog list linked: factory automation link-backlog)."
        )
    limits = resolve(row.limits)
    session = AutomationSession(
        enabled_by=actor, enabled_at=datetime.now(UTC), limits_snapshot=limits.as_dict()
    )
    db.add(session)
    db.flush()
    row.enabled = True
    row.session_id = session.session_id
    db.flush()
    return session


def disable(db: Session, *, actor: str, reason: str = "turned off by a person") -> bool:
    """Turn full automation off. True when it was on. ``actor`` may be the service itself (the
    fail-safe); turning off is always allowed."""
    row = state(db, lock=True)
    if not row.enabled:
        return False
    if row.session_id is not None:
        session = db.get(AutomationSession, row.session_id)
        if session is not None and session.disabled_at is None:
            session.disabled_by = (actor or "unknown").strip()
            session.disabled_at = datetime.now(UTC)
            session.disabled_reason = reason
    row.enabled = False
    row.session_id = None
    db.flush()
    return True


def set_limit(db: Session, *, actor: str, name: str, value: Any) -> AutomationLimits:
    """Change one limit (a person only). It applies from the next step the service takes."""
    actor = _require_person(actor)
    number = coerce(name, value)
    row = state(db, lock=True)
    limits = dict(row.limits or {})
    limits[name] = number
    row.limits = limits
    row.limits_updated_by = actor
    db.flush()
    return resolve(limits)


def set_repo_enabled(db: Session, *, actor: str, connection_id: uuid.UUID, enabled: bool) -> None:
    """Allow or stop full automation for one repository (a person only)."""
    _require_person(actor)
    conn = db.get(RepoConnection, connection_id)
    if conn is None or conn.archived_at is not None:
        raise AutomationSwitchError("No such repository connection.")
    if enabled and not conn.allowed:
        raise AutomationSwitchError(
            f"{conn.label} is not an allowed connection yet; verify it in Workspace → "
            "Repositories first."
        )
    conn.automation_enabled = enabled
    db.flush()


def link_backlog(
    db: Session, *, connection_id: uuid.UUID, list_id: str, name: str | None, url: str | None
) -> None:
    """Record ``list_id`` as the repository's backlog list (the only list automation reads)."""
    key = str(connection_id)
    link = db.get(ClickUpLink, (KIND_INTAKE, key))
    if link is None:
        db.add(ClickUpLink(kind=KIND_INTAKE, key=key, clickup_id=list_id, name=name, url=url))
    else:
        link.clickup_id, link.name, link.url = list_id, name, url
    db.flush()


def heartbeat(db: Session, *, runner_id: str, status: str) -> None:
    row = state(db)
    row.runner_id = runner_id
    row.runner_heartbeat_at = datetime.now(UTC)
    row.runner_status = status[:255]
    db.flush()


def sessions(db: Session, limit: int = 20) -> list[AutomationSession]:
    return list(
        db.execute(
            select(AutomationSession).order_by(AutomationSession.enabled_at.desc()).limit(limit)
        ).scalars()
    )


__all__ = [
    "KIND_INTAKE",
    "AutomationRepo",
    "AutomationSwitchError",
    "active_session",
    "current_limits",
    "disable",
    "enable",
    "heartbeat",
    "is_on",
    "link_backlog",
    "ready_repos",
    "repos",
    "sessions",
    "set_limit",
    "set_repo_enabled",
    "state",
]
