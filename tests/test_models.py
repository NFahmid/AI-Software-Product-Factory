"""Database/model tests for the persistence foundation.

These run against the real PostgreSQL database configured via DATABASE_URL
(docker-compose `postgres` service), to keep JSONB/UUID behaviour honest rather
than substituting SQLite. Each test runs inside a transaction that is
rolled back afterwards so tests don't leak data into each other.
"""

import uuid
from collections.abc import Generator
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    AgentExecution,
    AgentExecutionStatus,
    Approval,
    ApprovalDecision,
    ApprovalType,
    Artefact,
    ArtefactStatus,
    ArtefactType,
    AuditActorType,
    AuditEvent,
    AuditEventType,
    Workflow,
    WorkflowState,
    WorkflowStatus,
)
from gtaf_factory.database.session import engine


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


def make_workflow(db: Session, **overrides) -> Workflow:
    defaults = {"name": "Test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    return workflow


def test_workflow_can_be_created_and_persisted(db: Session) -> None:
    workflow = make_workflow(db)
    db.flush()

    assert workflow.workflow_id is not None
    assert isinstance(workflow.workflow_id, uuid.UUID)
    assert workflow.status == WorkflowStatus.ACTIVE
    assert workflow.current_state == WorkflowState.NEW
    assert workflow.iteration_count == 0
    assert workflow.created_at is not None
    assert workflow.updated_at is not None
    assert workflow.created_at.tzinfo is not None


def test_artefact_can_be_created_and_linked_to_workflow(db: Session) -> None:
    workflow = make_workflow(db)

    artefact = Artefact(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        version=1,
        content={"title": "As a user, I want..."},
        status=ArtefactStatus.DRAFT,
        produced_by="pm-agent",
        model_provider="openrouter/qwen/qwen3.8-27b:free",
        prompt_version="pm-v1",
        content_hash="deadbeef",
    )
    db.add(artefact)
    db.flush()

    assert artefact.id is not None
    assert artefact.workflow_id == workflow.workflow_id
    assert artefact.workflow.workflow_id == workflow.workflow_id
    assert workflow.artefacts[0].id == artefact.id


def test_multiple_artefact_versions_can_be_persisted(db: Session) -> None:
    workflow = make_workflow(db)
    lineage_id = uuid.uuid4()

    v1 = Artefact(
        artefact_id=lineage_id,
        workflow_id=workflow.workflow_id,
        type=ArtefactType.DESIGN,
        version=1,
        content={"draft": "v1"},
        produced_by="design-agent",
    )
    v2 = Artefact(
        artefact_id=lineage_id,
        workflow_id=workflow.workflow_id,
        type=ArtefactType.DESIGN,
        version=2,
        content={"draft": "v2"},
        produced_by="design-agent",
        parent_ids=[str(v1.id)] if v1.id else None,
    )
    db.add_all([v1, v2])
    db.flush()

    versions = (
        db.query(Artefact)
        .filter(Artefact.artefact_id == lineage_id)
        .order_by(Artefact.version)
        .all()
    )
    assert [a.version for a in versions] == [1, 2]
    assert versions[0].id != versions[1].id


def test_duplicate_artefact_version_is_rejected(db: Session) -> None:
    workflow = make_workflow(db)
    lineage_id = uuid.uuid4()

    db.add(
        Artefact(
            artefact_id=lineage_id,
            workflow_id=workflow.workflow_id,
            type=ArtefactType.DESIGN,
            version=1,
            content={},
            produced_by="design-agent",
        )
    )
    db.flush()

    db.add(
        Artefact(
            artefact_id=lineage_id,
            workflow_id=workflow.workflow_id,
            type=ArtefactType.DESIGN,
            version=1,
            content={},
            produced_by="design-agent",
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()


def test_agent_execution_can_be_created_and_linked_to_workflow(db: Session) -> None:
    workflow = make_workflow(db)

    execution = AgentExecution(
        workflow_id=workflow.workflow_id,
        agent_type="engineering",
        input_artefact_ids=[str(uuid.uuid4())],
        output_artefact_ids=None,
        model="qwen/qwen3.8-27b:free",
        provider="openrouter",
        status=AgentExecutionStatus.RUNNING,
        input_tokens=1200,
        output_tokens=None,
        estimated_cost=Decimal("0.045000"),
    )
    db.add(execution)
    db.flush()

    assert execution.execution_id is not None
    assert execution.workflow_id == workflow.workflow_id
    assert execution.completed_at is None
    assert execution.error_message is None
    assert execution.estimated_cost == Decimal("0.045000")
    assert workflow.agent_executions[0].execution_id == execution.execution_id


def test_approval_can_be_created_and_linked_to_workflow(db: Session) -> None:
    workflow = make_workflow(db)

    approval = Approval(
        workflow_id=workflow.workflow_id,
        approval_type=ApprovalType.PRODUCT_APPROVAL,
        decision=ApprovalDecision.APPROVED,
        approved_by="developer@example.com",
        comment="Looks good",
    )
    db.add(approval)
    db.flush()

    assert approval.approval_id is not None
    assert approval.timestamp is not None
    assert workflow.approvals[0].approval_id == approval.approval_id


def test_audit_event_can_be_created_and_linked_to_workflow(db: Session) -> None:
    workflow = make_workflow(db)

    event = AuditEvent(
        workflow_id=workflow.workflow_id,
        event_type=AuditEventType.WORKFLOW_CREATED,
        actor_type=AuditActorType.HUMAN,
        actor_id="developer@example.com",
        event_metadata={"source": "api", "ip": "127.0.0.1"},
    )
    db.add(event)
    db.flush()

    assert event.event_id is not None
    assert event.timestamp is not None
    assert workflow.audit_events[0].event_id == event.event_id


def test_jsonb_fields_persist_structured_data(db: Session) -> None:
    workflow = make_workflow(db)

    nested_content = {
        "story": "As a user...",
        "acceptance_criteria": ["AC1", "AC2"],
        "nested": {"a": 1, "b": [1, 2, 3]},
    }
    artefact = Artefact(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        version=1,
        content=nested_content,
        produced_by="pm-agent",
        parent_ids=["parent-1", "parent-2"],
    )
    db.add(artefact)
    db.flush()
    db.expire(artefact)

    reloaded = db.get(Artefact, artefact.id)
    assert reloaded is not None
    assert reloaded.content == nested_content
    assert reloaded.parent_ids == ["parent-1", "parent-2"]


def test_artefact_requires_existing_workflow(db: Session) -> None:
    db.add(
        Artefact(
            workflow_id=uuid.uuid4(),
            type=ArtefactType.USER_STORY,
            version=1,
            content={},
            produced_by="pm-agent",
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()


def test_workflow_iteration_count_defaults_to_zero(db: Session) -> None:
    workflow = make_workflow(db)
    assert workflow.iteration_count == 0


def test_workflow_current_state_defaults_to_new(db: Session) -> None:
    workflow = make_workflow(db)
    assert workflow.current_state == WorkflowState.NEW
