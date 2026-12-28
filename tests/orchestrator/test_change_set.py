"""The risky-change gate's decision (AWAITING_CHANGE_APPROVAL; red-team G3/G4).

Run against a throwaway database only (``DATABASE_URL``), never the dev database.
"""

from __future__ import annotations

import uuid
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow, WorkflowState
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.state_machine import (
    InvalidWorkflowTransitionError,
    WorkflowStateMachine,
)
from gtaf_factory.orchestrator.workflows.change_set import (
    ChangeSetDecision,
    ChangeSetService,
    pending_change_set,
    rejection_feedback,
)
from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
from gtaf_factory.orchestrator.workflows.intervention import InterventionNotAllowedError

ITEMS = [
    {"kind": "deleted_tests", "path": "tests/app.test.ts", "detail": "a test file is deleted"},
    {"kind": "install_script", "path": "package.json", "detail": "lifecycle script postinstall"},
]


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


def waiting_workflow(db: Session) -> Workflow:
    workflow = Workflow(name="change set gate", created_by="human")
    workflow.current_state = WorkflowState.ENGINEERING_RUNNING
    db.add(workflow)
    db.flush()
    ArtefactService(db).create(
        workflow.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        {
            "iteration": 1,
            "commit_sha": "a" * 40,
            "branch": "ai-factory/US-001-x",
            "risky_changes": ITEMS,
        },
        produced_by="engineer",
    )
    WorkflowStateMachine().transition(db, workflow, WorkflowState.AWAITING_CHANGE_APPROVAL)
    db.flush()
    return workflow


def test_the_pending_change_set_names_its_commit_and_items(db: Session) -> None:
    workflow = waiting_workflow(db)
    pending = pending_change_set(db, workflow.workflow_id)
    assert pending is not None
    assert pending.commit_sha == "a" * 40 and pending.branch == "ai-factory/US-001-x"
    assert [i["kind"] for i in pending.items] == ["deleted_tests", "install_script"]


def test_nothing_leaves_the_state_without_a_persons_decision(db: Session) -> None:
    workflow = waiting_workflow(db)
    for target in (WorkflowState.CI_RUNNING, WorkflowState.CHANGES_REQUIRED):
        with pytest.raises(InvalidWorkflowTransitionError):
            WorkflowStateMachine().transition(db, workflow, target)
    assert workflow.current_state is WorkflowState.AWAITING_CHANGE_APPROVAL


def test_approval_moves_on_to_ci(db: Session) -> None:
    workflow = waiting_workflow(db)
    result = ChangeSetService(db).decide(
        workflow.workflow_id, decision=ChangeSetDecision.APPROVE, decided_by="reviewer-a"
    )
    assert result.workflow.current_state is WorkflowState.CI_RUNNING
    assert result.approval.approval_type is ApprovalType.CHANGE_SET_APPROVAL
    assert result.approval.decision is ApprovalDecision.APPROVED


def test_rejection_needs_a_comment_and_feeds_the_next_run(db: Session) -> None:
    workflow = waiting_workflow(db)
    with pytest.raises(InvalidWorkflowOperationError):
        ChangeSetService(db).decide(
            workflow.workflow_id, decision=ChangeSetDecision.REJECT, decided_by="reviewer-a"
        )
    before = workflow.iteration_count
    ChangeSetService(db).decide(
        workflow.workflow_id,
        decision=ChangeSetDecision.REJECT,
        decided_by="reviewer-a",
        comment="Keep the tests; fix the code instead.",
    )
    assert workflow.current_state is WorkflowState.CHANGES_REQUIRED
    assert workflow.iteration_count == before + 1  # it counts like a CI or review send-back
    lines = rejection_feedback(db, workflow.workflow_id, iteration=2)
    assert "Keep the tests; fix the code instead." in lines[0]
    assert any("tests/app.test.ts" in line for line in lines)
    assert rejection_feedback(db, workflow.workflow_id, iteration=3) == []


def test_a_bot_cannot_decide(db: Session) -> None:
    workflow = waiting_workflow(db)
    with pytest.raises(InterventionNotAllowedError):
        ChangeSetService(db).decide(
            workflow.workflow_id,
            decision=ChangeSetDecision.APPROVE,
            decided_by="ai-factory-bot",
            actor_type="agent",
        )
    assert workflow.current_state is WorkflowState.AWAITING_CHANGE_APPROVAL


def test_one_decision_cannot_be_used_twice(db: Session) -> None:
    workflow = waiting_workflow(db)
    first = ChangeSetService(db).decide(
        workflow.workflow_id, decision=ChangeSetDecision.APPROVE, decided_by="reviewer-a"
    )
    # Back in the waiting state (a later run flagged again): the old approval does not count.
    workflow.current_state = WorkflowState.ENGINEERING_RUNNING
    db.flush()
    WorkflowStateMachine().transition(db, workflow, WorkflowState.AWAITING_CHANGE_APPROVAL)
    with pytest.raises(InvalidWorkflowTransitionError):
        WorkflowStateMachine().transition(
            db,
            workflow,
            WorkflowState.CI_RUNNING,
            resolution_approval_id=first.approval.approval_id,
        )


def test_a_decision_on_another_workflow_does_not_count(db: Session) -> None:
    workflow, other = waiting_workflow(db), waiting_workflow(db)
    stranger = Approval(
        workflow_id=other.workflow_id,
        approval_type=ApprovalType.CHANGE_SET_APPROVAL,
        decision=ApprovalDecision.APPROVED,
        approved_by="reviewer-a",
    )
    db.add(stranger)
    db.flush()
    with pytest.raises(InvalidWorkflowTransitionError):
        WorkflowStateMachine().transition(
            db, workflow, WorkflowState.CI_RUNNING, resolution_approval_id=stranger.approval_id
        )


def test_cancelling_the_usual_way_still_works(db: Session) -> None:
    workflow = waiting_workflow(db)
    WorkflowStateMachine().transition(db, workflow, WorkflowState.CANCELLED)
    assert workflow.current_state is WorkflowState.CANCELLED


def test_an_unknown_workflow_is_refused(db: Session) -> None:
    assert pending_change_set(db, uuid.uuid4()) is None
