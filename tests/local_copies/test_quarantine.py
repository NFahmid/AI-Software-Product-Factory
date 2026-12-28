"""A quarantined copy: the factory runs no git command in it until it is deleted."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import LocalCopy, LocalCopyStatus
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, copy_folder_name
from gtaf_factory.orchestrator.local_copies.models import LocalCopyError, PrepareStatus
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import Env


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def folder_of(env: Env) -> str:
    i = env.identity
    return copy_folder_name(i.gitlab_url, i.project_path, i.base_branch)


def test_a_quarantined_copy_is_marked_and_refuses_every_git_operation(
    env: Env, db: Session
) -> None:
    service = env.service(db)
    first = make_workflow(db)
    assert (
        service.prepare(first.workflow_id, env.identity, env.gitlab).status is PrepareStatus.READY
    )
    service.close()
    folder = folder_of(env)

    service.quarantine_copy(folder, "the app left 1 unsafe item(s) in the copy")

    layout = CopyLayout(env.root, folder)
    assert "unsafe item" in layout.quarantine_file.read_text(encoding="utf-8")
    db.expire_all()
    row = db.query(LocalCopy).filter(LocalCopy.folder == folder).one()
    assert row.status is LocalCopyStatus.QUARANTINED

    outcome = service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    assert outcome.status is PrepareStatus.FAILED
    assert "quarantined" in outcome.reason and "delete it" in outcome.reason

    copy = service.get_copy(row.copy_id)
    assert copy.quarantined
    with pytest.raises(LocalCopyError, match="quarantined"):
        service.refresh_copy(copy.copy_id, gitlab=env.gitlab)
    with pytest.raises(LocalCopyError, match="quarantined"):
        service.discard_local_edits(copy.copy_id, gitlab=env.gitlab)


def test_listing_keeps_the_quarantine_and_a_delete_still_works(env: Env, db: Session) -> None:
    service = env.service(db)
    wf = make_workflow(db)
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    service.close()
    folder = folder_of(env)
    service.quarantine_copy(folder, "reason")
    service.list_copies()  # reconcile must not turn it back into ACTIVE
    db.expire_all()
    row = db.query(LocalCopy).filter(LocalCopy.folder == folder).one()
    assert row.status is LocalCopyStatus.QUARANTINED
    service.delete_copy(row.copy_id, actor="a@b.c")
    assert not CopyLayout(env.root, folder).path.exists()
    db.expire_all()
    assert db.query(LocalCopy).filter(LocalCopy.folder == folder).one().status is (
        LocalCopyStatus.DELETED
    )


def test_quarantining_an_unknown_folder_never_raises(env: Env, db: Session) -> None:
    env.service(db).quarantine_copy("no-such-folder--main-00000000", "x")
