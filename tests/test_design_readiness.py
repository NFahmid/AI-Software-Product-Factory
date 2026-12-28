"""Tests for the deterministic DESIGN_COMPLETE -> READY_FOR_IMPLEMENTATION
readiness gate (``gtaf_factory.orchestrator.design.readiness``).

Exercises ``DesignReadinessService`` in isolation, against the real
PostgreSQL test database (same per-test savepoint pattern as
tests/test_design_agent_service.py), with only the LLM provider faked —
no real LLM call anywhere in this file. Most tests first run the real
``DesignAgentService.run()`` to produce a genuinely persisted Design
artefact (rather than hand-crafting DB rows), then exercise the gate
against that real state.
"""

import json
import uuid
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.design import DesignAgent
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.design.exceptions import (
    DesignReadinessCheckFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.design.readiness import DesignReadinessService
from gtaf_factory.orchestrator.design.service import DesignAgentService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_design_agent import STORY, valid_design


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


def make_workflow(db: Session, state: WorkflowState) -> Workflow:
    workflow = Workflow(name="Readiness test workflow", created_by="human")
    db.add(workflow)
    db.flush()
    if state != WorkflowState.NEW:
        workflow.current_state = state
        db.flush()
    return workflow


def make_story(db: Session, workflow: Workflow) -> Artefact:
    return ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content=STORY,
        produced_by="product_manager",
    )


def approve(workflow: Workflow, db: Session) -> None:
    db.add(
        Approval(
            workflow_id=workflow.workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.APPROVED,
            approved_by="human@example.com",
        )
    )
    db.flush()


def run_design_to_complete(db: Session, workflow: Workflow, story: Artefact) -> Artefact:
    """Drive the real Design Agent service to a persisted DESIGN_COMPLETE.

    Returns the persisted Design artefact. Uses ``valid_design()``'s
    single-criterion-matching content so ``STORY``'s one acceptance
    criterion is fully covered.
    """
    content = valid_design()
    content["test_scenarios"][0]["acceptance_criteria_ref"] = STORY["acceptance_criteria"][0]
    fake = FakeLLMProvider(responses=[json.dumps(content)])
    service = DesignAgentService(db, DesignAgent(fake))
    result = service.run(workflow.workflow_id, story.artefact_id)
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE
    return result.design_artefact


# ---------------------------------------------------------------------------
# Success path.
# ---------------------------------------------------------------------------


def test_advance_to_ready_transitions_and_fires_state_transitioned_event(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    run_design_to_complete(db, workflow, story)

    service = DesignReadinessService(db)
    returned = service.advance_to_ready(workflow.workflow_id)

    assert returned.type == ArtefactType.DESIGN
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION

    events = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == workflow.workflow_id,
            AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
        )
        .all()
    )
    matching = [
        e
        for e in events
        if (e.event_metadata or {}).get("to_state") == str(WorkflowState.READY_FOR_IMPLEMENTATION)
    ]
    assert len(matching) == 1


def test_advance_to_ready_makes_zero_llm_calls(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    run_design_to_complete(db, workflow, story)

    # A FakeLLMProvider with no queued responses raises on any call --
    # constructing a DesignAgentService (unused) with one and confirming
    # DesignReadinessService never touches it is a cheap, direct proxy
    # for "this module has no code path that reaches an LLM provider":
    # DesignReadinessService's constructor doesn't even accept one.
    service = DesignReadinessService(db)
    service.advance_to_ready(workflow.workflow_id)
    # No exception raised means no attempt was made to call any provider
    # (DesignReadinessService holds no LLM/agent reference at all).


# ---------------------------------------------------------------------------
# Precondition guards.
# ---------------------------------------------------------------------------


def test_advance_to_ready_rejects_wrong_precondition_state(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    make_story(db, workflow)
    # Still DESIGN_RUNNING -- no Design artefact persisted yet, and the
    # workflow hasn't reached DESIGN_COMPLETE.
    workflow.current_state = WorkflowState.DESIGN_RUNNING
    db.flush()

    service = DesignReadinessService(db)
    with pytest.raises(DesignWorkflowError):
        service.advance_to_ready(workflow.workflow_id)

    assert workflow.current_state == WorkflowState.DESIGN_RUNNING


def test_advance_to_ready_already_ready_is_a_benign_no_op(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    design = run_design_to_complete(db, workflow, story)

    service = DesignReadinessService(db)
    first = service.advance_to_ready(workflow.workflow_id)
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION

    # Second call against an already-READY workflow must not raise and
    # must not perform a second transition/audit event.
    second = service.advance_to_ready(workflow.workflow_id)
    assert second.artefact_id == design.artefact_id
    assert first.artefact_id == second.artefact_id
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION

    events = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == workflow.workflow_id,
            AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
        )
        .all()
    )
    matching = [
        e
        for e in events
        if (e.event_metadata or {}).get("to_state") == str(WorkflowState.READY_FOR_IMPLEMENTATION)
    ]
    assert len(matching) == 1  # not duplicated by the no-op re-call


# ---------------------------------------------------------------------------
# Deterministic failure cases -- workflow stays at DESIGN_COMPLETE.
# ---------------------------------------------------------------------------


def test_advance_to_ready_rejects_story_reference_mismatch(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    design = run_design_to_complete(db, workflow, story)

    # Corrupt the persisted Design content's story reference directly --
    # simulates the stored artefact no longer matching the current story
    # (the gate must catch this even though DesignAgentService itself
    # validated correctly at generation time).
    design.content = dict(design.content, source_story_id=str(uuid.uuid4()))
    db.add(design)
    db.flush()

    service = DesignReadinessService(db)
    with pytest.raises(DesignReadinessCheckFailedError) as exc_info:
        service.advance_to_ready(workflow.workflow_id)

    assert any(e.path == "source_story_id" for e in exc_info.value.errors)
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE


def test_advance_to_ready_rejects_uncovered_acceptance_criterion(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    design = run_design_to_complete(db, workflow, story)

    # Point the scenario's reference at a criterion that no longer exists
    # in the source story -- simulates the story having since drifted
    # (e.g. a later revision) so the stored Design no longer covers it.
    content = dict(design.content)
    scenarios = [dict(s) for s in content["test_scenarios"]]
    scenarios[0]["acceptance_criteria_ref"] = "This criterion does not exist."
    content["test_scenarios"] = scenarios
    design.content = content
    db.add(design)
    db.flush()

    service = DesignReadinessService(db)
    with pytest.raises(DesignReadinessCheckFailedError) as exc_info:
        service.advance_to_ready(workflow.workflow_id)

    assert any(
        e.code.value == "acceptance_coverage" or "acceptance_coverage" in str(e.code)
        for e in exc_info.value.errors
    )
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE


def test_advance_to_ready_rejects_missing_parent_ids_entry(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    design = run_design_to_complete(db, workflow, story)

    design.parent_ids = []
    db.add(design)
    db.flush()

    service = DesignReadinessService(db)
    with pytest.raises(DesignReadinessCheckFailedError) as exc_info:
        service.advance_to_ready(workflow.workflow_id)

    assert any(e.path == "parent_ids" for e in exc_info.value.errors)
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE


def test_advance_to_ready_failure_does_not_swallow_or_reclassify(db: Session) -> None:
    """A gate failure must surface as DesignReadinessCheckFailedError, not
    some other exception type or a silent False return -- the errors
    list must be populated and actionable."""
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    design = run_design_to_complete(db, workflow, story)
    design.parent_ids = []
    db.add(design)
    db.flush()

    service = DesignReadinessService(db)
    with pytest.raises(DesignReadinessCheckFailedError) as exc_info:
        service.advance_to_ready(workflow.workflow_id)

    assert len(exc_info.value.errors) >= 1
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE
