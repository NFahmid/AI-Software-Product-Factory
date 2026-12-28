"""Tests for the workflow control API and checkpoint mechanism.

Runs against the real PostgreSQL database (see tests/test_models.py's
docstring for the rationale). Each test isolated in a rolled-back
transaction/savepoint, with FastAPI's ``get_db`` dependency overridden to
hand every request the *same* savepoint-bound session the test uses, so
requests made through ``TestClient`` and assertions made directly against
the ``db`` fixture see the same uncommitted data (a genuinely separate
``SessionLocal()`` per request, as the app uses in production, would not
see this test's uncommitted rows).
"""

import uuid
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.database.models import (
    Approval,
    AuditEvent,
    Checkpoint,
    CheckpointStatus,
    Workflow,
    WorkflowState,
)
from gtaf_factory.database.session import engine, get_db
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener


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
def client(db: Session) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


# The human actor's identity for approval-gate requests — a required
# request header (api.dependencies.get_human_actor_id), never a JSON
# body field: the server derives identity itself rather than trusting a
# client-supplied value.
ACTOR_HEADERS = {"X-Actor-Id": "developer@example.com"}
# The approval policy (policies/approval_policy.yaml) requires a comment to reject.
REJECT_BODY = {"comment": "not ready"}


def move_to_state(db: Session, workflow: Workflow, *states: WorkflowState) -> None:
    """Drive a workflow through a sequence of valid transitions (simulating what a
    future PM Agent/orchestrator would do), with the audit listener attached so
    each hop is recorded — mirrors how WorkflowService drives transitions.
    """
    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])
    for state in states:
        machine.transition(db, workflow, state)
    db.flush()


def make_workflow_at(db: Session, state: WorkflowState, **overrides) -> Workflow:
    defaults = {"name": "Test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    if state != WorkflowState.NEW:
        path = {
            WorkflowState.AWAITING_PRODUCT_APPROVAL: [
                WorkflowState.PM_RUNNING,
                WorkflowState.AWAITING_PRODUCT_APPROVAL,
            ],
            WorkflowState.APPROVED_FOR_DESIGN: [
                WorkflowState.PM_RUNNING,
                WorkflowState.AWAITING_PRODUCT_APPROVAL,
                WorkflowState.APPROVED_FOR_DESIGN,
            ],
            WorkflowState.DESIGN_RUNNING: [
                WorkflowState.PM_RUNNING,
                WorkflowState.AWAITING_PRODUCT_APPROVAL,
                WorkflowState.APPROVED_FOR_DESIGN,
                WorkflowState.DESIGN_RUNNING,
            ],
            WorkflowState.ENGINEERING_RUNNING: [
                WorkflowState.PM_RUNNING,
                WorkflowState.AWAITING_PRODUCT_APPROVAL,
                WorkflowState.APPROVED_FOR_DESIGN,
                WorkflowState.DESIGN_RUNNING,
                WorkflowState.DESIGN_COMPLETE,
                WorkflowState.READY_FOR_IMPLEMENTATION,
                WorkflowState.ENGINEERING_RUNNING,
            ],
        }[state]
        move_to_state(db, workflow, *path)
    return workflow


# ---------------------------------------------------------------------------
# TEST 1 — Create workflow
# ---------------------------------------------------------------------------


def test_create_workflow_returns_201_with_new_state(client: TestClient) -> None:
    response = client.post(
        "/workflows",
        json={
            "title": "Missed Reading Schedule",
            "description": "Users lose progress when they miss scheduled reading sessions.",
            "source": "human",
            "context": "Example application",
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "created"
    assert body["current_state"] == "NEW"
    assert uuid.UUID(body["workflow_id"])


def test_create_workflow_persists_workflow_row(client: TestClient, db: Session) -> None:
    response = client.post("/workflows", json={"title": "T", "description": "D"})
    workflow_id = uuid.UUID(response.json()["workflow_id"])
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.NEW


def test_create_workflow_creates_initial_artefact(client: TestClient, db: Session) -> None:
    from gtaf_factory.database.models import Artefact

    response = client.post("/workflows", json={"title": "T", "description": "D"})
    workflow_id = uuid.UUID(response.json()["workflow_id"])

    artefacts = db.query(Artefact).filter(Artefact.workflow_id == workflow_id).all()
    assert len(artefacts) == 1
    assert artefacts[0].content["title"] == "T"
    assert artefacts[0].content["description"] == "D"


def test_create_workflow_records_audit_event(client: TestClient, db: Session) -> None:
    response = client.post("/workflows", json={"title": "T", "description": "D"})
    workflow_id = uuid.UUID(response.json()["workflow_id"])

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "WORKFLOW_CREATED" in event_types
    assert "ARTEFACT_CREATED" in event_types
    assert "CHECKPOINT_CREATED" in event_types


def test_create_workflow_creates_initial_checkpoint(client: TestClient, db: Session) -> None:
    response = client.post("/workflows", json={"title": "T", "description": "D"})
    workflow_id = uuid.UUID(response.json()["workflow_id"])

    checkpoints = db.query(Checkpoint).filter(Checkpoint.workflow_id == workflow_id).all()
    assert len(checkpoints) == 1
    assert checkpoints[0].state == WorkflowState.NEW
    assert checkpoints[0].status == CheckpointStatus.VALID


def test_create_workflow_rejects_invalid_payload(client: TestClient) -> None:
    response = client.post("/workflows", json={"title": ""})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# TEST 2 — Get workflow
# ---------------------------------------------------------------------------


def test_get_workflow_returns_200_with_correct_data(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.NEW, name="Inspect me")

    response = client.get(f"/workflows/{workflow.workflow_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["workflow_id"] == str(workflow.workflow_id)
    assert body["name"] == "Inspect me"
    assert body["current_state"] == "NEW"
    assert body["iteration_count"] == 0
    assert "created_at" in body
    assert "updated_at" in body


# ---------------------------------------------------------------------------
# TEST 3 — Approve product
# ---------------------------------------------------------------------------


def test_approve_product_succeeds_from_awaiting_approval(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product",
        json={"comment": "looks good"},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "APPROVED_FOR_DESIGN"


def test_approve_product_creates_approval_record(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert len(approvals) == 1
    assert str(approvals[0].decision) == "APPROVED"
    assert approvals[0].approved_by == ACTOR_HEADERS["X-Actor-Id"]


def test_approve_product_records_audit_events(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "HUMAN_APPROVAL" in event_types
    assert "STATE_TRANSITIONED" in event_types


def test_approve_product_creates_checkpoint(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    checkpoint = CheckpointService(db).get_latest_valid(workflow.workflow_id)
    assert checkpoint.state == WorkflowState.APPROVED_FOR_DESIGN


# ---------------------------------------------------------------------------
# TEST 4 — Reject product
# ---------------------------------------------------------------------------


def test_reject_product_transitions_to_product_rejected(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/reject-product",
        json={"comment": "not ready"},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "PRODUCT_REJECTED"


def test_reject_product_creates_rejection_approval_record(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/reject-product",
        json={"comment": "not ready"},
        headers=ACTOR_HEADERS,
    )

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert len(approvals) == 1
    assert str(approvals[0].decision) == "REJECTED"
    assert approvals[0].comment == "not ready"


def test_reject_product_records_audit_event(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/reject-product", json=REJECT_BODY, headers=ACTOR_HEADERS
    )

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "HUMAN_REJECTION" in event_types


def test_reject_product_creates_checkpoint(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/reject-product", json=REJECT_BODY, headers=ACTOR_HEADERS
    )

    checkpoint = CheckpointService(db).get_latest_valid(workflow.workflow_id)
    assert checkpoint.state == WorkflowState.PRODUCT_REJECTED


def test_rejected_workflow_does_not_proceed_to_design(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/reject-product", json=REJECT_BODY, headers=ACTOR_HEADERS
    )

    # PRODUCT_REJECTED has no outgoing transitions -- confirm a
    # subsequent approve attempt cannot move it to APPROVED_FOR_DESIGN.
    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert response.status_code == 409
    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.PRODUCT_REJECTED


# ---------------------------------------------------------------------------
# TEST 5 — Invalid approval transition
# ---------------------------------------------------------------------------


def test_approve_product_from_wrong_state_returns_409(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.DESIGN_RUNNING)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    assert response.status_code == 409
    assert "DESIGN_RUNNING" in response.json()["detail"]


def test_approve_product_from_wrong_state_does_not_change_state(
    client: TestClient, db: Session
) -> None:
    workflow = make_workflow_at(db, WorkflowState.DESIGN_RUNNING)

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.DESIGN_RUNNING


def test_approve_product_from_wrong_state_creates_no_approval(
    client: TestClient, db: Session
) -> None:
    workflow = make_workflow_at(db, WorkflowState.DESIGN_RUNNING)

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert approvals == []


# ---------------------------------------------------------------------------
# TEST 6 — Workflow not found
# ---------------------------------------------------------------------------


def test_get_workflow_not_found_returns_404(client: TestClient) -> None:
    response = client.get(f"/workflows/{uuid.uuid4()}")
    assert response.status_code == 404


def test_approve_product_not_found_returns_404(client: TestClient) -> None:
    response = client.post(
        f"/workflows/{uuid.uuid4()}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert response.status_code == 404


def test_reject_product_not_found_returns_404(client: TestClient) -> None:
    response = client.post(
        f"/workflows/{uuid.uuid4()}/reject-product", json=REJECT_BODY, headers=ACTOR_HEADERS
    )
    assert response.status_code == 404


def test_resume_not_found_returns_404(client: TestClient) -> None:
    response = client.post(f"/workflows/{uuid.uuid4()}/resume")
    assert response.status_code == 404


def test_audit_not_found_returns_404(client: TestClient) -> None:
    response = client.get(f"/workflows/{uuid.uuid4()}/audit")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# TEST 7 — Audit history
# ---------------------------------------------------------------------------


def test_audit_history_is_chronological_and_covers_the_lifecycle(
    client: TestClient, db: Session
) -> None:
    create_response = client.post("/workflows", json={"title": "Audit chain", "description": "D"})
    workflow_id = create_response.json()["workflow_id"]
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    move_to_state(db, workflow, WorkflowState.PM_RUNNING, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS)

    response = client.get(f"/workflows/{workflow_id}/audit")
    assert response.status_code == 200
    events = response.json()["events"]

    event_types = [e["event_type"] for e in events]
    assert "WORKFLOW_CREATED" in event_types
    assert "STATE_TRANSITIONED" in event_types
    assert "HUMAN_APPROVAL" in event_types

    # Chronological: WORKFLOW_CREATED must precede HUMAN_APPROVAL, and the
    # final transition into APPROVED_FOR_DESIGN must also precede it
    # (both were written before HUMAN_APPROVAL in WorkflowService.approve_product).
    assert event_types.index("WORKFLOW_CREATED") < event_types.index("HUMAN_APPROVAL")
    last_transition_index = max(i for i, t in enumerate(event_types) if t == "STATE_TRANSITIONED")
    assert last_transition_index < event_types.index("HUMAN_APPROVAL")


# ---------------------------------------------------------------------------
# TEST 8 — Resume from checkpoint
# ---------------------------------------------------------------------------


def test_resume_loads_latest_checkpoint(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.APPROVED_FOR_DESIGN)
    # A checkpoint already exists from AWAITING_PRODUCT_APPROVAL's approval
    # path in a real flow; here we create one explicitly to simulate an
    # interruption after a valid checkpoint was already written.
    CheckpointService(db).create(
        workflow_id=workflow.workflow_id, state=WorkflowState.APPROVED_FOR_DESIGN
    )

    response = client.post(f"/workflows/{workflow.workflow_id}/resume")

    assert response.status_code == 200
    body = response.json()
    assert body["current_state"] == "APPROVED_FOR_DESIGN"
    assert uuid.UUID(body["resumed_from_checkpoint_id"])


def test_resume_does_not_restart_from_new(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.DESIGN_RUNNING)
    CheckpointService(db).create(
        workflow_id=workflow.workflow_id, state=WorkflowState.DESIGN_RUNNING
    )

    response = client.post(f"/workflows/{workflow.workflow_id}/resume")

    assert response.status_code == 200
    assert response.json()["current_state"] == "DESIGN_RUNNING"
    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.DESIGN_RUNNING


def test_resume_does_not_regenerate_artefacts(client: TestClient, db: Session) -> None:
    from gtaf_factory.database.models import Artefact

    workflow = make_workflow_at(db, WorkflowState.APPROVED_FOR_DESIGN)
    from gtaf_factory.database.models.artefact import ArtefactType
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"x": 1},
        produced_by="human",
    )
    db.flush()
    CheckpointService(db).create(
        workflow_id=workflow.workflow_id, state=WorkflowState.APPROVED_FOR_DESIGN
    )
    before_count = db.query(Artefact).filter(Artefact.workflow_id == workflow.workflow_id).count()

    response = client.post(f"/workflows/{workflow.workflow_id}/resume")

    assert response.status_code == 200
    after_count = db.query(Artefact).filter(Artefact.workflow_id == workflow.workflow_id).count()
    assert after_count == before_count
    assert response.json()["artefact_count"] == before_count


def test_resume_logs_resume_audit_event(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.APPROVED_FOR_DESIGN)
    CheckpointService(db).create(
        workflow_id=workflow.workflow_id, state=WorkflowState.APPROVED_FOR_DESIGN
    )

    client.post(f"/workflows/{workflow.workflow_id}/resume")

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "WORKFLOW_RESUMED" in event_types


# ---------------------------------------------------------------------------
# TEST 9 — Resume without checkpoint
# ---------------------------------------------------------------------------


def test_resume_without_checkpoint_returns_clear_error(client: TestClient, db: Session) -> None:
    # A workflow row with no checkpoint at all (bypassing the service,
    # which always creates one on create_workflow -- this simulates data
    # that predates checkpointing, or a checkpoint-less edge case).
    workflow = Workflow(
        name="No checkpoint", created_by="developer@example.com", current_state=WorkflowState.NEW
    )
    db.add(workflow)
    db.flush()

    response = client.post(f"/workflows/{workflow.workflow_id}/resume")

    assert response.status_code == 409
    assert "checkpoint" in response.json()["detail"].lower()


def test_resume_without_checkpoint_does_not_corrupt_state(client: TestClient, db: Session) -> None:
    workflow = Workflow(
        name="No checkpoint", created_by="developer@example.com", current_state=WorkflowState.NEW
    )
    db.add(workflow)
    db.flush()

    client.post(f"/workflows/{workflow.workflow_id}/resume")

    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.NEW


def test_resume_on_terminal_state_returns_409(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    move_to_state(db, workflow, WorkflowState.PRODUCT_REJECTED)
    CheckpointService(db).create(
        workflow_id=workflow.workflow_id, state=WorkflowState.PRODUCT_REJECTED
    )

    response = client.post(f"/workflows/{workflow.workflow_id}/resume")

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# TEST 10 — Failed transition preserves state
# ---------------------------------------------------------------------------


def test_invalid_transition_preserves_workflow_state(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.NEW)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    assert response.status_code == 409
    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.NEW


def test_invalid_transition_does_not_create_checkpoint(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.NEW)
    checkpoints_before = (
        db.query(Checkpoint).filter(Checkpoint.workflow_id == workflow.workflow_id).count()
    )

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    checkpoints_after = (
        db.query(Checkpoint).filter(Checkpoint.workflow_id == workflow.workflow_id).count()
    )
    assert checkpoints_after == checkpoints_before


def test_invalid_transition_preserves_prior_audit_trail(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.NEW)
    events_before = (
        db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).count()
    )

    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert response.status_code == 409

    events_after = (
        db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).count()
    )
    # No new HUMAN_APPROVAL/STATE_TRANSITIONED event was added by the
    # failed attempt; prior events (if any) are untouched.
    assert events_after == events_before


# ---------------------------------------------------------------------------
# TEST 11 — Request product revision
# ---------------------------------------------------------------------------


def test_request_revision_transitions_to_pm_running(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={"comment": "Narrow the story to rescheduling only."},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "PM_RUNNING"


def test_request_revision_creates_approval_record(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={"comment": "Narrow the story."},
        headers=ACTOR_HEADERS,
    )

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert len(approvals) == 1
    assert str(approvals[0].decision) == "REVISION_REQUESTED"
    assert approvals[0].comment == "Narrow the story."
    assert approvals[0].approved_by == ACTOR_HEADERS["X-Actor-Id"]


def test_request_revision_records_audit_event(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={"comment": "Narrow the story."},
        headers=ACTOR_HEADERS,
    )

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "HUMAN_REVISION_REQUESTED" in event_types
    assert "STATE_TRANSITIONED" in event_types


def test_request_revision_rejects_empty_comment(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={"comment": ""},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 422


def test_request_revision_rejects_missing_comment(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 422


def test_request_revision_from_wrong_state_returns_409(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.DESIGN_RUNNING)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={"comment": "x"},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 409
    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.DESIGN_RUNNING


def test_request_revision_not_found_returns_404(client: TestClient) -> None:
    response = client.post(
        f"/workflows/{uuid.uuid4()}/request-product-revision",
        json={"comment": "x"},
        headers=ACTOR_HEADERS,
    )
    assert response.status_code == 404


def test_revision_requires_actor_header(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/request-product-revision",
        json={"comment": "x"},
    )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# TEST 12 — Cancel workflow
# ---------------------------------------------------------------------------


def test_cancel_from_awaiting_approval_transitions_to_cancelled(
    client: TestClient, db: Session
) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/cancel",
        json={"comment": "No longer needed."},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "CANCELLED"


def test_cancel_creates_approval_record(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/cancel",
        json={"comment": "No longer needed."},
        headers=ACTOR_HEADERS,
    )

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert len(approvals) == 1
    assert str(approvals[0].decision) == "CANCELLED"
    assert approvals[0].approved_by == ACTOR_HEADERS["X-Actor-Id"]


def test_cancel_records_audit_event(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(f"/workflows/{workflow.workflow_id}/cancel", json={}, headers=ACTOR_HEADERS)

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "WORKFLOW_CANCELLED" in event_types
    assert "STATE_TRANSITIONED" in event_types


def test_cancelled_workflow_does_not_proceed(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(f"/workflows/{workflow.workflow_id}/cancel", json={}, headers=ACTOR_HEADERS)

    # CANCELLED has no outgoing transitions -- confirm a subsequent
    # approve attempt cannot move it anywhere.
    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert response.status_code == 409
    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.CANCELLED


def test_cancel_from_already_cancelled_returns_409(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    client.post(f"/workflows/{workflow.workflow_id}/cancel", json={}, headers=ACTOR_HEADERS)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/cancel", json={}, headers=ACTOR_HEADERS
    )

    assert response.status_code == 409


def test_cancel_not_found_returns_404(client: TestClient) -> None:
    response = client.post(f"/workflows/{uuid.uuid4()}/cancel", json={}, headers=ACTOR_HEADERS)
    assert response.status_code == 404


def test_cancel_requires_actor_header(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(f"/workflows/{workflow.workflow_id}/cancel", json={})

    assert response.status_code == 401


def test_cancel_from_design_running_also_succeeds(client: TestClient, db: Session) -> None:
    """Cancellation is allowed from any state the state machine permits,
    not only AWAITING_PRODUCT_APPROVAL -- reuses the existing, already
    generically-defined CANCELLABLE_STATES rather than a narrower rule."""
    workflow = make_workflow_at(db, WorkflowState.DESIGN_RUNNING)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/cancel", json={}, headers=ACTOR_HEADERS
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "CANCELLED"


# ---------------------------------------------------------------------------
# TEST 13 — Security: identity and actor-type boundaries
# ---------------------------------------------------------------------------


def test_approve_requires_actor_header(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(f"/workflows/{workflow.workflow_id}/approve-product", json={})

    assert response.status_code == 401


def test_reject_requires_actor_header(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(f"/workflows/{workflow.workflow_id}/reject-product", json={})

    assert response.status_code == 401


def test_blank_actor_header_is_rejected(client: TestClient, db: Session) -> None:
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    response = client.post(
        f"/workflows/{workflow.workflow_id}/approve-product",
        json={},
        headers={"X-Actor-Id": "   "},
    )

    assert response.status_code == 401


def test_client_supplied_approver_identity_in_body_is_ignored(
    client: TestClient, db: Session
) -> None:
    """A client cannot override the server-derived actor by adding an
    'approved_by' field to the request body -- ApprovalRequest has no
    such field, so FastAPI/Pydantic silently drops any extra key, and
    the recorded approver is always the X-Actor-Id header value."""
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    client.post(
        f"/workflows/{workflow.workflow_id}/approve-product",
        json={"approved_by": "someone-else@example.com"},
        headers=ACTOR_HEADERS,
    )

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert len(approvals) == 1
    assert approvals[0].approved_by == ACTOR_HEADERS["X-Actor-Id"]
    assert approvals[0].approved_by != "someone-else@example.com"


def test_pm_agent_execution_never_records_a_human_approval(client: TestClient, db: Session) -> None:
    """AI self-approval prevention: nothing the PM Agent does on its own
    (state transition into AWAITING_PRODUCT_APPROVAL) can itself create
    an Approval row or a HUMAN_APPROVAL event -- only an authenticated
    human request through approve-product/reject-product/
    request-product-revision does."""
    workflow = make_workflow_at(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)

    approvals = db.query(Approval).filter(Approval.workflow_id == workflow.workflow_id).all()
    assert approvals == []
    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow.workflow_id).all()
    event_types = {str(e.event_type) for e in events}
    assert "HUMAN_APPROVAL" not in event_types
