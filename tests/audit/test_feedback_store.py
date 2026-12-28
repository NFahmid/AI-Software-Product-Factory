"""``factory feedback`` stores a HUMAN_FEEDBACK artefact in the chain (real PostgreSQL)."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.quality_metrics import workflow_metrics
from gtaf_factory.orchestrator.feedback import FeedbackError, record_feedback


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


def test_feedback_is_stored_under_the_latest_delivery_and_counted(db: Session) -> None:
    workflow = Workflow(name="feedback", created_by="tester")
    db.add(workflow)
    db.flush()
    with pytest.raises(FeedbackError, match="no engineering run"):
        record_feedback(db, workflow.workflow_id, actor="a", verdict="merged")

    run = ArtefactService(db).create(
        workflow.workflow_id, ArtefactType.ENGINEERING_RUN, {"iteration": 1}, produced_by="t"
    )
    stored = record_feedback(
        db,
        workflow.workflow_id,
        actor="reviewer@example.com",
        verdict="changes_requested",
        defects=[{"stage": "engineering", "summary": "note lost when the app is killed"}],
    )
    assert stored.type is ArtefactType.HUMAN_FEEDBACK
    assert stored.parent_ids == [str(run.artefact_id)]
    q = workflow_metrics(db, workflow.workflow_id)
    assert q.escaped_by_stage == {"engineering": 1} and q.human_verdict == "changes_requested"

    with pytest.raises(FeedbackError):
        record_feedback(db, workflow.workflow_id, actor="a", verdict="looks fine")
