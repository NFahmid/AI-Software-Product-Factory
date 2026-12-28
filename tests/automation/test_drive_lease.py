"""One process drives a workflow at a time (``orchestrator.workflows.drive_lease``)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session

from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.workflows.drive_lease import drive_lease, lease_is_held


@contextmanager
def _session() -> Iterator[Session]:
    db = Session(bind=engine)
    try:
        yield db
    finally:
        db.close()


def test_a_second_process_cannot_drive_a_workflow_that_is_being_driven() -> None:
    workflow_id = uuid.uuid4()
    with drive_lease(_session, workflow_id) as first:
        assert first is True
        with drive_lease(_session, workflow_id) as second:
            assert second is False
        assert lease_is_held(_session, workflow_id) is True
    # released when the first run stops
    assert lease_is_held(_session, workflow_id) is False
    with drive_lease(_session, workflow_id) as again:
        assert again is True


def test_leases_of_different_workflows_do_not_block_each_other() -> None:
    with drive_lease(_session, uuid.uuid4()) as a, drive_lease(_session, uuid.uuid4()) as b:
        assert a is True and b is True
