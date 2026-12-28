"""Setting repositories up for full automation: enable each one and link its ClickUp backlog list.

One repository at a time, or every connected one in a single step (the menu's "All repositories"
and ``factory automation enable-repo --all``). Each repository is set up in its own transaction:
when its backlog list cannot be linked, it is not left enabled, and the others still go ahead.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.automation.intake import BacklogLinkError, LinkedBacklog, link_backlog_list

SessionFactory = Callable[[], AbstractContextManager[Session]]


@dataclass(frozen=True)
class RepoSetup:
    """How setting one repository up ended."""

    label: str
    backlog: LinkedBacklog | None = None
    #: Why it was not set up (nothing was changed for that repository).
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def set_up_repo(
    db: Session, *, actor: str, connection_id: uuid.UUID, transport: Any = None
) -> LinkedBacklog:
    """Enable automation on one repository and create or adopt its backlog list. Does not commit.

    Raises ``switch.AutomationSwitchError`` or ``BacklogLinkError``; the caller then rolls back.
    """
    switch.set_repo_enabled(db, actor=actor, connection_id=connection_id, enabled=True)
    return link_backlog_list(db, connection_id, create=True, transport=transport)


def set_up_all(sessions: SessionFactory, *, actor: str, transport: Any = None) -> list[RepoSetup]:
    """Set every connected repository up, each in its own transaction; one result per repository."""
    with sessions() as db:
        repos = switch.repos(db)
    results: list[RepoSetup] = []
    for repo in repos:
        with sessions() as db:
            try:
                linked = set_up_repo(
                    db, actor=actor, connection_id=repo.connection_id, transport=transport
                )
                db.commit()
            except (switch.AutomationSwitchError, BacklogLinkError) as exc:
                db.rollback()
                results.append(RepoSetup(repo.label, error=str(exc)))
                continue
        results.append(RepoSetup(repo.label, backlog=linked))
    return results


def stop_all(sessions: SessionFactory, *, actor: str) -> list[str]:
    """Stop automation on every repository where it is enabled; the labels that were stopped."""
    stopped: list[str] = []
    with sessions() as db:
        for repo in switch.repos(db):
            if repo.enabled:
                switch.set_repo_enabled(
                    db, actor=actor, connection_id=repo.connection_id, enabled=False
                )
                stopped.append(repo.label)
        db.commit()
    return stopped


def describe(result: RepoSetup) -> str:
    """One line for a person: what was set up, or why not."""
    if result.error is not None:
        return f"{result.label}: not set up: {result.error}"
    assert result.backlog is not None
    line = f"{result.label}: automation enabled, backlog list {result.backlog.name}"
    line += f" ({result.backlog.list_id})"
    if result.backlog.missing_statuses:
        line += (
            "; add these statuses to the list in ClickUp (List settings > Statuses): "
            + ", ".join(result.backlog.missing_statuses)
        )
    return line


__all__ = ["RepoSetup", "SessionFactory", "describe", "set_up_all", "set_up_repo", "stop_all"]
