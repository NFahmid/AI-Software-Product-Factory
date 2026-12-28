"""Running one agent "as if in the flow", without moving or changing the demo workflow.

Every single-agent re-run happens inside a database transaction that is **always rolled back**:

1. the latest saved outputs of the upstream agents are laid over the demo workflow's stored
   artefacts (as new versions, only when they differ), so the agent sees what the pipeline would
   have handed it;
2. the workflow's state is set to the one the agent's stage starts from;
3. the real stage code runs (the same service the pipeline calls: prompt, validation, retries);
4. the caller reads the output and its cost, then the transaction ends and **nothing is kept**.

The workflow in the database is therefore never advanced, rewound or edited by a re-run; its state
and artefacts are exactly what the full run left. The state is set directly in step 2 (the state
machine has no backwards edges, which is the point of the machine, and this is the one place that
bypasses it), so this module must only ever run on a session returned by one of the scopes below.

This is development tooling. It is not imported by the product and is deleted before production.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Connection, Engine, delete, update
from sqlalchemy.orm import Session

from devtools.demo_workflow.capture import newest
from devtools.demo_workflow.store import DemoStore
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService

OVERLAY_ACTOR = "demo-overlay"

#: The state each re-runnable agent's stage starts from.
START_STATE = {
    "pm": WorkflowState.NEW,
    "design": WorkflowState.APPROVED_FOR_DESIGN,
    "review": WorkflowState.REVIEW_RUNNING,
}


@contextmanager
def rolled_back_session(engine: Engine | None = None) -> Iterator[Session]:
    """A session whose every write, commits included, is undone when the block ends."""
    if engine is None:
        from gtaf_factory.cli.context import (
            _engine,  # the CLI's engine: it has a bounded connect time
        )

        engine = _engine()
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if outer.is_active:
            outer.rollback()
        connection.close()


@contextmanager
def savepoint_session(connection: Connection) -> Iterator[Session]:
    """The same inside a transaction that already exists (tests): rolled back to a savepoint."""
    outer = connection.begin_nested()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if outer.is_active:
            outer.rollback()


def digest(content: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()


def rewind(db: Session, workflow_id: uuid.UUID, state: WorkflowState) -> None:
    """Set the workflow's state (inside the always-rolled-back transaction only)."""
    db.execute(
        update(Workflow).where(Workflow.workflow_id == workflow_id).values(current_state=state)
    )
    db.flush()
    db.expire_all()


def drop_reviews(db: Session, workflow_id: uuid.UUID) -> None:
    """Forget the stored review, so the Reviewer reviews again instead of returning it."""
    db.execute(
        delete(Artefact).where(
            Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.REVIEW_REPORT
        )
    )
    db.flush()
    db.expire_all()


def _lay(
    artefacts: ArtefactService, row: Artefact | None, content: dict[str, Any], parents: list[Any]
) -> bool:
    """Add ``content`` as the next version of ``row``'s lineage unless it is already the latest."""
    if row is None or digest(content) == digest(row.content):
        return False
    artefacts.create_version(
        row.artefact_id,
        content,
        produced_by=OVERLAY_ACTOR,
        actor_type=AuditActorType.SYSTEM,
        parent_ids=parents or None,
    )
    return True


def overlay(
    db: Session, workflow_id: uuid.UUID, store: DemoStore, agents: Iterable[str]
) -> list[str]:
    """Lay the latest saved outputs of ``agents`` (``pm``, ``design``) over the stored artefacts.

    Returns what was laid, for display. Each lineage gets at most one extra version (the saved
    latest), whatever number the store gives it: what matters is the content.
    """
    artefacts = ArtefactService(db)
    laid: list[str] = []
    wanted = set(agents)

    if "pm" in wanted and (saved := store.latest("pm")) is not None:
        opportunity = newest(db, workflow_id, ArtefactType.PRODUCT_OPPORTUNITY)
        story = newest(db, workflow_id, ArtefactType.USER_STORY)
        if _lay(artefacts, opportunity, saved.content["opportunity"], []):
            laid.append(f"PM v{saved.version} (opportunity)")
        if story is not None and opportunity is not None:
            # A re-run's story names the opportunity it was written with, which was rolled back
            # with that run; point it at the demo workflow's own opportunity instead.
            content = dict(saved.content["user_story"])
            content["source_opportunity_ids"] = [str(opportunity.artefact_id)]
            if _lay(artefacts, story, content, [opportunity.artefact_id]):
                laid.append(f"PM v{saved.version} (user story)")

    if "design" in wanted and (saved := store.latest("design")) is not None:
        design = newest(db, workflow_id, ArtefactType.DESIGN)
        if _lay(artefacts, design, saved.content, []):
            laid.append(f"Design v{saved.version}")

    db.flush()
    db.expire_all()
    return laid
