"""Setting every repository up at once: enable automation and link its backlog list, each in its
own transaction. ClickUp is replaced by a fake ``link_backlog_list``; throwaway database only."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.automation import setup as repo_setup
from gtaf_factory.automation import switch
from gtaf_factory.automation.intake import BacklogLinkError, LinkedBacklog
from gtaf_factory.database.models.repo_connection import RepoConnection
from tests.automation.conftest import PERSON, make_repo


def _sessions(db: Session):  # noqa: ANN202
    @contextmanager
    def factory() -> Iterator[Session]:
        yield db

    return factory


@pytest.fixture()
def fake_link(monkeypatch: pytest.MonkeyPatch) -> dict[uuid.UUID, str]:
    """Links a list called 'Backlog' for every repository, except those mapped to an error."""
    failures: dict[uuid.UUID, str] = {}

    def link(db: Session, connection_id: uuid.UUID, **_kw: object) -> LinkedBacklog:
        if connection_id in failures:
            raise BacklogLinkError(failures[connection_id])
        switch.link_backlog(
            db,
            connection_id=connection_id,
            list_id=f"L-{connection_id.hex[:6]}",
            name="Backlog",
            url=None,
        )
        return LinkedBacklog(f"L-{connection_id.hex[:6]}", "Backlog", None, ("ready for ai",))

    monkeypatch.setattr(repo_setup, "link_backlog_list", link)
    return failures


def _mine(
    results: list[repo_setup.RepoSetup], *repos: RepoConnection
) -> dict[str, repo_setup.RepoSetup]:
    labels = {r.label for r in repos}
    return {r.label: r for r in results if r.label in labels}


def test_every_repository_is_enabled_and_gets_its_backlog_list(
    db: Session, fake_link: dict[uuid.UUID, str]
) -> None:
    first = make_repo(db, enabled=False, backlog=None)
    second = make_repo(db, enabled=False, backlog=None)

    results = _mine(repo_setup.set_up_all(_sessions(db), actor=PERSON), first, second)

    assert all(r.ok for r in results.values()) and len(results) == 2
    for repo in (first, second):
        db.refresh(repo)
        assert repo.automation_enabled
        found = next(r for r in switch.repos(db) if r.connection_id == repo.connection_id)
        assert found.backlog_list_id == f"L-{repo.connection_id.hex[:6]}"
    line = repo_setup.describe(results[first.label])
    assert "automation enabled" in line and "ready for ai" in line


def test_a_repository_whose_list_cannot_be_linked_is_left_off_and_the_others_go_ahead(
    db: Session, fake_link: dict[uuid.UUID, str]
) -> None:
    broken = make_repo(db, enabled=False, backlog=None)
    fine = make_repo(db, enabled=False, backlog=None)
    fake_link[broken.connection_id] = "ClickUp: no access to the folder"
    db.commit()  # the failed set-up rolls back to here, as a fresh session would

    results = _mine(repo_setup.set_up_all(_sessions(db), actor=PERSON), broken, fine)

    assert not results[broken.label].ok
    assert "no access" in repo_setup.describe(results[broken.label])
    assert results[fine.label].ok
    db.refresh(broken)
    db.refresh(fine)
    assert not broken.automation_enabled
    assert fine.automation_enabled


def test_a_repository_not_yet_allowed_is_reported_not_enabled(
    db: Session, fake_link: dict[uuid.UUID, str]
) -> None:
    pending = make_repo(db, enabled=False, backlog=None)
    pending.allowed = False
    db.commit()  # the failed set-up rolls back to here, as a fresh session would

    results = _mine(repo_setup.set_up_all(_sessions(db), actor=PERSON), pending)

    assert "not an allowed connection" in (results[pending.label].error or "")
    db.refresh(pending)
    assert not pending.automation_enabled


def test_only_a_person_sets_repositories_up(db: Session, fake_link: dict[uuid.UUID, str]) -> None:
    repo = make_repo(db, enabled=False, backlog=None)
    db.commit()  # the failed set-up rolls back to here, as a fresh session would

    results = _mine(repo_setup.set_up_all(_sessions(db), actor="automation:runner"), repo)

    assert not results[repo.label].ok
    db.refresh(repo)
    assert not repo.automation_enabled


def test_stop_all_stops_every_enabled_repository(db: Session) -> None:
    on = make_repo(db, enabled=True)
    off = make_repo(db, enabled=False)

    stopped = repo_setup.stop_all(_sessions(db), actor=PERSON)

    assert on.label in stopped and off.label not in stopped
    db.refresh(on)
    assert not on.automation_enabled
