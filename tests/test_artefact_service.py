"""Tests for ArtefactService / AuditService.

Runs against the real PostgreSQL database (see tests/test_models.py's
docstring for the rationale), with each test isolated in a rolled-back
transaction/savepoint.
"""

import uuid
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    AuditActorType,
    AuditEventType,
    Workflow,
)
from gtaf_factory.database.models.artefact import ArtefactStatus, ArtefactType
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts import (
    ArtefactNotFoundError,
    ArtefactService,
    InvalidParentArtefactError,
    WorkflowNotFoundError,
    calculate_content_hash,
)
from gtaf_factory.orchestrator.artefacts.hashing import canonical_json
from gtaf_factory.orchestrator.audit import AuditService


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


@pytest.fixture()
def artefacts(db: Session) -> ArtefactService:
    return ArtefactService(db)


@pytest.fixture()
def audit(db: Session) -> AuditService:
    return AuditService(db)


def make_workflow(db: Session, **overrides) -> Workflow:
    defaults = {"name": "Test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    return workflow


# ---------------------------------------------------------------------------
# Artefact creation
# ---------------------------------------------------------------------------


def test_create_artefact_succeeds(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)

    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"story": "As a user, I want..."},
        produced_by="pm-agent",
    )

    assert artefact.id is not None
    assert artefact.artefact_id is not None
    assert artefact.version == 1


def test_created_artefact_is_persisted(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"notes": "..."},
        produced_by="human",
    )
    db.commit()

    reloaded = artefacts.get(artefact.id)
    assert reloaded.content == {"notes": "..."}


def test_created_artefact_persists_required_metadata(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.DESIGN,
        content={"spec": "..."},
        produced_by="design-agent",
        status=ArtefactStatus.PENDING_APPROVAL,
        model_provider="openrouter/qwen/qwen3.8-27b:free",
        prompt_version="design-v1",
    )

    assert artefact.produced_by == "design-agent"
    assert artefact.status == ArtefactStatus.PENDING_APPROVAL
    assert artefact.model_provider == "openrouter/qwen/qwen3.8-27b:free"
    assert artefact.prompt_version == "design-v1"


def test_create_artefact_rejects_nonexistent_workflow(artefacts: ArtefactService) -> None:
    with pytest.raises(WorkflowNotFoundError):
        artefacts.create(
            workflow_id=uuid.uuid4(),
            type=ArtefactType.RESEARCH,
            content={},
            produced_by="human",
        )


def test_create_artefact_can_link_to_execution(db: Session, artefacts: ArtefactService) -> None:
    from gtaf_factory.database.models import AgentExecution, AgentExecutionStatus

    workflow = make_workflow(db)
    execution = AgentExecution(
        workflow_id=workflow.workflow_id,
        agent_type="pm",
        status=AgentExecutionStatus.SUCCEEDED,
    )
    db.add(execution)
    db.flush()

    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={},
        produced_by="pm-agent",
        execution_id=execution.execution_id,
    )
    assert artefact.execution_id == execution.execution_id


# ---------------------------------------------------------------------------
# Versioning
# ---------------------------------------------------------------------------


def test_first_version_is_version_1(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    assert artefact.version == 1


def test_create_version_creates_version_2(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    v2 = artefacts.create_version(
        artefact_id=v1.artefact_id, content={"v": 2}, produced_by="pm-agent"
    )
    assert v2.version == 2
    assert v2.artefact_id == v1.artefact_id


def test_version_1_remains_unchanged_after_new_version(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    artefacts.create_version(artefact_id=v1.artefact_id, content={"v": 2}, produced_by="pm-agent")

    reloaded_v1 = artefacts.get_version(v1.artefact_id, 1)
    assert reloaded_v1.content == {"v": 1}
    assert reloaded_v1.id == v1.id


def test_version_2_contains_new_content(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    artefacts.create_version(artefact_id=v1.artefact_id, content={"v": 2}, produced_by="pm-agent")

    v2 = artefacts.get_version(v1.artefact_id, 2)
    assert v2.content == {"v": 2}


def test_latest_version_returns_version_2(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    artefacts.create_version(artefact_id=v1.artefact_id, content={"v": 2}, produced_by="pm-agent")

    latest = artefacts.get_latest_version(v1.artefact_id)
    assert latest.version == 2


def test_version_history_returns_both_versions(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    artefacts.create_version(artefact_id=v1.artefact_id, content={"v": 2}, produced_by="pm-agent")

    history = artefacts.get_history(v1.artefact_id)
    assert [a.version for a in history] == [1, 2]


def test_version_numbers_increase_correctly_across_many_versions(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.DESIGN,
        content={"v": 1},
        produced_by="design-agent",
    )
    for i in range(2, 6):
        artefacts.create_version(
            artefact_id=v1.artefact_id, content={"v": i}, produced_by="design-agent"
        )

    history = artefacts.get_history(v1.artefact_id)
    assert [a.version for a in history] == [1, 2, 3, 4, 5]


def test_create_version_inherits_type_and_workflow(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.DESIGN,
        content={},
        produced_by="design-agent",
    )
    v2 = artefacts.create_version(
        artefact_id=v1.artefact_id, content={"revised": True}, produced_by="design-agent"
    )
    assert v2.type == ArtefactType.DESIGN
    assert v2.workflow_id == workflow.workflow_id


def test_create_version_of_nonexistent_lineage_raises(artefacts: ArtefactService) -> None:
    with pytest.raises(ArtefactNotFoundError):
        artefacts.create_version(artefact_id=uuid.uuid4(), content={}, produced_by="pm-agent")


def test_create_version_can_replace_the_parents_without_touching_earlier_versions(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    first_parent = artefacts.create(workflow.workflow_id, ArtefactType.ENGINEERING_RUN, {}, "e")
    second_parent = artefacts.create(workflow.workflow_id, ArtefactType.ENGINEERING_RUN, {}, "e")
    v1 = artefacts.create(
        workflow.workflow_id,
        ArtefactType.CI_RESULT,
        {"v": 1},
        "validation_engine",
        parent_ids=[first_parent.artefact_id],
    )
    inherited = artefacts.create_version(v1.artefact_id, {"v": 2}, "validation_engine")
    replaced = artefacts.create_version(
        v1.artefact_id, {"v": 3}, "validation_engine", parent_ids=[second_parent.artefact_id]
    )

    assert inherited.parent_ids == [str(first_parent.artefact_id)]  # default: inherit
    assert replaced.parent_ids == [str(second_parent.artefact_id)]
    assert artefacts.get_version(v1.artefact_id, 1).parent_ids == [str(first_parent.artefact_id)]
    assert artefacts.get_version(v1.artefact_id, 2).parent_ids == [str(first_parent.artefact_id)]


def test_create_version_validates_replacement_parents(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    other = make_workflow(db, name="Other workflow")
    foreign = artefacts.create(other.workflow_id, ArtefactType.ENGINEERING_RUN, {}, "e")
    v1 = artefacts.create(workflow.workflow_id, ArtefactType.CI_RESULT, {"v": 1}, "validation")

    with pytest.raises(InvalidParentArtefactError):
        artefacts.create_version(v1.artefact_id, {"v": 2}, "v", parent_ids=[foreign.artefact_id])
    with pytest.raises(ArtefactNotFoundError):
        artefacts.create_version(v1.artefact_id, {"v": 2}, "v", parent_ids=[uuid.uuid4()])
    assert [a.version for a in artefacts.get_history(v1.artefact_id)] == [1]


# ---------------------------------------------------------------------------
# Parent relationships
# ---------------------------------------------------------------------------


def test_child_artefact_can_reference_a_parent_at_creation(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    opportunity = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
        parent_ids=[research.artefact_id],
    )
    assert opportunity.parent_ids == [str(research.artefact_id)]


def test_create_rejects_nonexistent_parent(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    with pytest.raises(ArtefactNotFoundError):
        artefacts.create(
            workflow_id=workflow.workflow_id,
            type=ArtefactType.PRODUCT_OPPORTUNITY,
            content={},
            produced_by="pm-agent",
            parent_ids=[uuid.uuid4()],
        )


def test_create_rejects_parent_from_different_workflow(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow_a = make_workflow(db, name="A")
    workflow_b = make_workflow(db, name="B")
    research = artefacts.create(
        workflow_id=workflow_a.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )

    with pytest.raises(InvalidParentArtefactError):
        artefacts.create(
            workflow_id=workflow_b.workflow_id,
            type=ArtefactType.PRODUCT_OPPORTUNITY,
            content={},
            produced_by="pm-agent",
            parent_ids=[research.artefact_id],
        )


def test_link_parent_preserves_existing_parent_relationships(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    parent_a = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    parent_b = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    child = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
        parent_ids=[parent_a.artefact_id],
    )

    artefacts.link_parent(child, parent_b)

    assert child.parent_ids is not None
    assert set(child.parent_ids) == {str(parent_a.artefact_id), str(parent_b.artefact_id)}


def test_link_parent_rejects_self_reference(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )

    with pytest.raises(InvalidParentArtefactError):
        artefacts.link_parent(artefact, artefact)


def test_link_parent_rejects_cross_workflow_parent(db: Session, artefacts: ArtefactService) -> None:
    workflow_a = make_workflow(db, name="A")
    workflow_b = make_workflow(db, name="B")
    child = artefacts.create(
        workflow_id=workflow_a.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
    )
    other_workflow_artefact = artefacts.create(
        workflow_id=workflow_b.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )

    with pytest.raises(InvalidParentArtefactError):
        artefacts.link_parent(child, other_workflow_artefact)


def test_link_parent_is_idempotent(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    parent = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    child = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
        parent_ids=[parent.artefact_id],
    )

    artefacts.link_parent(child, parent)
    artefacts.link_parent(child, parent)

    assert child.parent_ids == [str(parent.artefact_id)]


def test_get_children_returns_linked_children(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    opportunity = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
        parent_ids=[research.artefact_id],
    )

    children = artefacts.get_children(research.artefact_id)
    assert [c.id for c in children] == [opportunity.id]


def test_get_parents_returns_latest_version_of_each_parent(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"v": 1},
        produced_by="human",
    )
    artefacts.create_version(
        artefact_id=research.artefact_id, content={"v": 2}, produced_by="human"
    )
    opportunity = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
        parent_ids=[research.artefact_id],
    )

    parents = artefacts.get_parents(opportunity.artefact_id)
    assert len(parents) == 1
    assert parents[0].version == 2


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------


def test_get_artefact_by_id(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    created = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    fetched = artefacts.get(created.id)
    assert fetched.id == created.id


def test_get_artefact_by_id_raises_when_missing(artefacts: ArtefactService) -> None:
    with pytest.raises(ArtefactNotFoundError):
        artefacts.get(uuid.uuid4())


def test_get_version_raises_when_missing(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    created = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    with pytest.raises(ArtefactNotFoundError):
        artefacts.get_version(created.artefact_id, 99)


def test_get_workflow_artefacts_returns_all_lineages_and_versions(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    artefacts.create_version(
        artefact_id=research.artefact_id, content={"v": 2}, produced_by="human"
    )
    artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={},
        produced_by="pm-agent",
        parent_ids=[research.artefact_id],
    )

    workflow_artefacts = artefacts.get_for_workflow(workflow.workflow_id)
    assert len(workflow_artefacts) == 3


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------


def test_same_content_produces_same_hash() -> None:
    content = {"a": 1, "b": 2}
    assert calculate_content_hash(content) == calculate_content_hash(dict(content))


def test_different_content_produces_different_hash() -> None:
    assert calculate_content_hash({"a": 1}) != calculate_content_hash({"a": 2})


def test_json_key_ordering_does_not_change_hash() -> None:
    ordered_one = {"a": 1, "b": 2, "c": 3}
    ordered_two = {"c": 3, "a": 1, "b": 2}
    assert calculate_content_hash(ordered_one) == calculate_content_hash(ordered_two)


def test_nested_key_ordering_does_not_change_hash() -> None:
    a = {"outer": {"z": 1, "a": 2}, "list": [1, 2, 3]}
    b = {"list": [1, 2, 3], "outer": {"a": 2, "z": 1}}
    assert calculate_content_hash(a) == calculate_content_hash(b)


def test_canonical_json_is_deterministic() -> None:
    content = {"b": 1, "a": 2}
    assert canonical_json(content) == canonical_json({"a": 2, "b": 1})


def test_created_artefact_hash_matches_standalone_calculation(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    content = {"story": "As a user..."}
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content=content,
        produced_by="pm-agent",
    )
    assert artefact.content_hash == calculate_content_hash(content)


# ---------------------------------------------------------------------------
# Audit integration
# ---------------------------------------------------------------------------


def test_artefact_creation_records_artefact_created_event(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"x": 1},
        produced_by="human",
    )

    events = audit.list_for_workflow(workflow.workflow_id)
    created_events = [e for e in events if e.event_type == AuditEventType.ARTEFACT_CREATED]
    assert len(created_events) == 1
    metadata = created_events[0].event_metadata
    assert metadata is not None
    assert metadata["artefact_id"] == str(artefact.artefact_id)
    assert metadata["version"] == 1
    assert metadata["content_hash"] == artefact.content_hash
    assert metadata["artefact_type"] == str(ArtefactType.RESEARCH)


def test_new_version_records_artefact_version_created_event(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    v1 = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"v": 1},
        produced_by="pm-agent",
    )
    artefacts.create_version(artefact_id=v1.artefact_id, content={"v": 2}, produced_by="pm-agent")

    events = audit.list_for_workflow(workflow.workflow_id)
    version_events = [e for e in events if e.event_type == AuditEventType.ARTEFACT_VERSION_CREATED]
    assert len(version_events) == 1
    assert version_events[0].event_metadata == {
        "artefact_id": str(v1.artefact_id),
        "version": 2,
        "previous_version": 1,
    }


def test_audit_events_retrievable_by_workflow(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    events = audit.list_for_workflow(workflow.workflow_id)
    assert len(events) >= 1


def test_audit_events_retrievable_by_artefact(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    events = audit.list_for_artefact(artefact.artefact_id)
    assert len(events) == 1
    assert events[0].event_type == AuditEventType.ARTEFACT_CREATED


def test_audit_service_exposes_no_update_or_delete_methods() -> None:
    assert not hasattr(AuditService, "update")
    assert not hasattr(AuditService, "delete")


def test_audit_record_rejects_nonexistent_workflow(audit: AuditService) -> None:
    from gtaf_factory.orchestrator.audit import WorkflowNotFoundError as AuditWorkflowNotFoundError

    with pytest.raises(AuditWorkflowNotFoundError):
        audit.record(
            workflow_id=uuid.uuid4(),
            event_type=AuditEventType.WORKFLOW_CREATED,
            actor_type=AuditActorType.SYSTEM,
        )


# ---------------------------------------------------------------------------
# State transition audit (state machine hook -> AuditService integration)
# ---------------------------------------------------------------------------


def test_valid_state_transition_creates_state_transitioned_event(db: Session) -> None:
    from gtaf_factory.database.models import WorkflowState
    from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener

    workflow = make_workflow(db)
    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])

    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    audit = AuditService(db)
    events = audit.list_for_workflow(workflow.workflow_id)
    transitioned = [e for e in events if e.event_type == AuditEventType.STATE_TRANSITIONED]
    assert len(transitioned) == 1
    assert transitioned[0].event_metadata == {
        "from_state": "NEW",
        "to_state": "PM_RUNNING",
        "workflow_id": str(workflow.workflow_id),
    }


def test_invalid_state_transition_does_not_create_transition_event(db: Session) -> None:
    from gtaf_factory.database.models import WorkflowState
    from gtaf_factory.orchestrator.state_machine import (
        InvalidWorkflowTransitionError,
        WorkflowStateMachine,
        make_audit_listener,
    )

    workflow = make_workflow(db, current_state=WorkflowState.PM_RUNNING)
    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])

    with pytest.raises(InvalidWorkflowTransitionError):
        machine.transition(db, workflow, WorkflowState.ENGINEERING_RUNNING)

    audit = AuditService(db)
    events = audit.list_for_workflow(workflow.workflow_id)
    assert [e for e in events if e.event_type == AuditEventType.STATE_TRANSITIONED] == []


def test_invalid_state_transition_does_not_modify_workflow_state(db: Session) -> None:
    from gtaf_factory.database.models import WorkflowState
    from gtaf_factory.orchestrator.state_machine import (
        InvalidWorkflowTransitionError,
        WorkflowStateMachine,
        make_audit_listener,
    )

    workflow = make_workflow(db, current_state=WorkflowState.PM_RUNNING)
    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])

    with pytest.raises(InvalidWorkflowTransitionError):
        machine.transition(db, workflow, WorkflowState.ENGINEERING_RUNNING)

    assert workflow.current_state == WorkflowState.PM_RUNNING


# ---------------------------------------------------------------------------
# Transactional behavior
# ---------------------------------------------------------------------------


def test_artefact_and_audit_event_persist_together(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    """A committed artefact creation and its audit event are both visible afterwards.

    Uses ``db.expire_all()`` + a fresh read on the *same* session/connection
    after commit (rather than a second ``SessionLocal()``), consistent with
    the fixture's savepoint-based isolation (see the ``db`` fixture above):
    the outer transaction that owns the savepoint is only ever rolled back
    at teardown, so a genuinely separate connection cannot see this test's
    data even after ``db.commit()`` releases the savepoint.
    """
    workflow = make_workflow(db)
    artefact = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={},
        produced_by="human",
    )
    db.commit()
    db.expire_all()

    reloaded = artefacts.get(artefact.id)
    events = audit.list_for_workflow(workflow.workflow_id)

    assert reloaded is not None
    assert any(e.event_type == AuditEventType.ARTEFACT_CREATED for e in events)


def test_failed_creation_leaves_no_partial_artefact_or_audit_record(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)

    with pytest.raises(ArtefactNotFoundError):
        artefacts.create(
            workflow_id=workflow.workflow_id,
            type=ArtefactType.PRODUCT_OPPORTUNITY,
            content={},
            produced_by="pm-agent",
            parent_ids=[uuid.uuid4()],
        )

    assert artefacts.get_for_workflow(workflow.workflow_id) == []
    assert audit.list_for_workflow(workflow.workflow_id) == []


# ---------------------------------------------------------------------------
# Traceability chain demonstration
# ---------------------------------------------------------------------------


def test_full_traceability_chain_research_to_engineering_task(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db, name="Traceability demo")

    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"summary": "Users struggle with X"},
        produced_by="human",
    )
    opportunity = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={"opportunity": "Solve X"},
        produced_by="product_manager",
        parent_ids=[research.artefact_id],
    )
    story = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content={"story": "As a user, I want to solve X"},
        produced_by="product_manager",
        parent_ids=[opportunity.artefact_id],
    )
    design = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.DESIGN,
        content={"design": "..."},
        produced_by="design_agent",
        parent_ids=[story.artefact_id],
    )
    engineering_task = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.ENGINEERING_TASK,
        content={"task": "Implement X"},
        produced_by="engineering_agent",
        parent_ids=[design.artefact_id],
    )

    assert opportunity.parent_ids == [str(research.artefact_id)]
    assert story.parent_ids == [str(opportunity.artefact_id)]
    assert design.parent_ids == [str(story.artefact_id)]
    assert engineering_task.parent_ids == [str(design.artefact_id)]

    assert [c.id for c in artefacts.get_children(research.artefact_id)] == [opportunity.id]
    assert [c.id for c in artefacts.get_children(opportunity.artefact_id)] == [story.id]
    assert [c.id for c in artefacts.get_children(story.artefact_id)] == [design.id]
    assert [c.id for c in artefacts.get_children(design.artefact_id)] == [engineering_task.id]

    workflow_artefacts = artefacts.get_for_workflow(workflow.workflow_id)
    assert len(workflow_artefacts) == 5
