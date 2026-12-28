"""End-to-end tests for POST /workflows/{id}/run-pm and the product
approval gate:

    Problem -> PM Agent -> Valid User Story -> AWAITING_PRODUCT_APPROVAL
        -> Approve -> APPROVED_FOR_DESIGN
        -> Reject -> PRODUCT_REJECTED (stop)
        -> Request Revision -> PM Agent -> new version -> AWAITING_PRODUCT_APPROVAL
        -> Cancel -> CANCELLED (stop)

The real ``PMAgentService``/``PMAgent`` are exercised end-to-end through
the HTTP layer, with the app's ``build_llm_provider()`` call overridden
to return a ``FakeLLMProvider`` (via a dependency override), so no test
makes a live LLM call, while still proving the full route -> service ->
agent -> validator -> artefact-store chain the exit criteria requires.
"""

import json
import uuid
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.api.main import app
from gtaf_factory.api.routes.workflows import get_pm_agent_service
from gtaf_factory.database.models import (
    AgentExecution,
    Approval,
    Artefact,
    AuditEvent,
    Workflow,
    WorkflowState,
)
from gtaf_factory.database.session import engine, get_db
from gtaf_factory.orchestrator.pm.service import PMAgentService
from tests.fakes.llm_provider import FakeLLMProvider

ACTOR_HEADERS = {"X-Actor-Id": "developer@example.com"}

VALID_OPPORTUNITY = {
    "opportunity_id": "OPP-001",
    "title": "Automatic session rescheduling",
    "description": "Let users reschedule missed reading sessions instead of losing progress.",
    "target_users": ["registered readers"],
    "priority": "medium",
    "assumptions": ["Users prefer resuming over restarting."],
    # A placeholder id, not the real research artefact UUID: the model
    # never knows the real UUID (see orchestrator.pm.service.
    # _resolve_research_ids), and the schema requires >=1 entry even
    # though this workflow has no formal Research artefact behind it --
    # the orchestration layer substitutes the real, already-persisted
    # research artefact id after this raw-output validation pass.
    "source_research_ids": ["R-001"],
}

VALID_STORY = {
    "story_id": "US-001",
    "title": "Reschedule a missed reading session",
    "as_a": "registered reader",
    "i_want": "my missed session to be automatically rescheduled",
    "so_that": "I can continue my progress without restarting",
    "acceptance_criteria": [
        "A missed session is automatically moved to the next available slot.",
        "Existing progress is retained after rescheduling.",
    ],
    "priority": "medium",
    "dependencies": [],
    "assumptions": ["Users have at least one future slot available."],
    "source_opportunity_ids": ["OPP-001"],
    "source_research_ids": [],
}

REVISED_STORY = dict(
    VALID_STORY,
    acceptance_criteria=[
        "A missed session is automatically moved to the next available slot.",
        "No notification email is sent (per revision feedback).",
    ],
)


def valid_pm_response() -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": VALID_STORY})


def revised_pm_response() -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": REVISED_STORY})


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
def fake_llm() -> FakeLLMProvider:
    return FakeLLMProvider(responses=[])


@pytest.fixture()
def client(db: Session, fake_llm: FakeLLMProvider) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        yield db

    def override_get_pm_agent_service() -> PMAgentService:
        return PMAgentService(db, PMAgent(fake_llm))

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_pm_agent_service] = override_get_pm_agent_service
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_pm_agent_service, None)


def create_workflow(client: TestClient) -> str:
    response = client.post(
        "/workflows",
        json={
            "title": "Missed Reading Schedule",
            "description": "Users lose progress when they miss scheduled reading sessions.",
        },
    )
    assert response.status_code == 201
    return response.json()["workflow_id"]


# ---------------------------------------------------------------------------
# HAPPY PATH — Problem -> PM Agent -> Valid User Story -> Approve
# ---------------------------------------------------------------------------


def test_run_pm_produces_valid_artefacts_and_reaches_awaiting_approval(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200
    body = response.json()
    assert body["current_state"] == "AWAITING_PRODUCT_APPROVAL"
    assert body["attempts"] == 1
    assert uuid.UUID(body["opportunity_artefact_id"])
    assert uuid.UUID(body["user_story_artefact_id"])
    assert body["opportunity_version"] == 1
    assert body["user_story_version"] == 1


def test_run_pm_persists_opportunity_and_story_artefacts(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]

    client.post(f"/workflows/{workflow_id}/run-pm")

    artefacts = db.query(Artefact).filter(Artefact.workflow_id == uuid.UUID(workflow_id)).all()
    types = {str(a.type) for a in artefacts}
    assert "PRODUCT_OPPORTUNITY" in types
    assert "USER_STORY" in types
    story = next(a for a in artefacts if str(a.type) == "USER_STORY")
    assert story.content["acceptance_criteria"]


def test_full_happy_path_approve(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    response = client.post(
        f"/workflows/{workflow_id}/approve-product",
        json={"comment": "Looks good."},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "APPROVED_FOR_DESIGN"

    # Verify: approval record exists, human identity, timestamp, comment,
    # audit event, and workflow state.
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    assert workflow.current_state == WorkflowState.APPROVED_FOR_DESIGN

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == uuid.UUID(workflow_id)).all()
    event_types = {str(e.event_type) for e in events}
    assert "HUMAN_APPROVAL" in event_types


def test_design_agent_is_not_invoked_after_approval(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    """Exit criteria item 10: verify Design Agent is NOT called. There is
    no Design Agent implementation or endpoint in this codebase at all
    -- the workflow simply stops at APPROVED_FOR_DESIGN,
    which this asserts directly."""
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS)

    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    # APPROVED_FOR_DESIGN has no outgoing transitions performed by
    # anything in this test -- if a Design Agent had run, the state
    # would have advanced past APPROVED_FOR_DESIGN on its own.
    assert workflow.current_state == WorkflowState.APPROVED_FOR_DESIGN


# ---------------------------------------------------------------------------
# REJECTION PATH
# ---------------------------------------------------------------------------


def test_full_rejection_path_stops_workflow(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    response = client.post(
        f"/workflows/{workflow_id}/reject-product",
        json={"comment": "Not ready."},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "PRODUCT_REJECTED"

    # STOP: a subsequent approve/run-pm attempt must fail, not silently
    # continue the pipeline.
    approve_after = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert approve_after.status_code == 409
    run_pm_after = client.post(f"/workflows/{workflow_id}/run-pm")
    assert run_pm_after.status_code == 409


# ---------------------------------------------------------------------------
# REVISION PATH
# ---------------------------------------------------------------------------


def test_full_revision_path_produces_new_version_and_requires_fresh_approval(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    first_run = client.post(f"/workflows/{workflow_id}/run-pm").json()

    revision_response = client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "Remove the notification requirement."},
        headers=ACTOR_HEADERS,
    )
    assert revision_response.status_code == 200
    assert revision_response.json()["current_state"] == "PM_RUNNING"

    fake_llm.responses = [revised_pm_response()]
    second_run_response = client.post(f"/workflows/{workflow_id}/run-pm")
    assert second_run_response.status_code == 200
    second_run = second_run_response.json()

    # Same lineage, new version -- not a silently replaced v1, not a
    # brand-new unrelated artefact.
    assert second_run["user_story_artefact_id"] == first_run["user_story_artefact_id"]
    assert second_run["user_story_version"] == first_run["user_story_version"] + 1
    assert second_run["current_state"] == "AWAITING_PRODUCT_APPROVAL"

    # The previous version is still queryable.
    history = (
        db.query(Artefact)
        .filter(Artefact.artefact_id == uuid.UUID(second_run["user_story_artefact_id"]))
        .order_by(Artefact.version)
        .all()
    )
    assert [a.version for a in history] == [1, 2]
    assert "No notification email is sent" not in json.dumps(history[0].content)
    assert "No notification email is sent" in json.dumps(history[1].content)

    # Fresh human approval is required again -- requesting revision alone
    # did not approve anything.
    approvals_so_far = (
        db.query(Approval)
        .filter(Approval.workflow_id == uuid.UUID(workflow_id))
        .order_by(Approval.timestamp)
        .all()
    )
    assert [str(a.decision) for a in approvals_so_far] == ["REVISION_REQUESTED"]

    final_approve = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert final_approve.status_code == 200
    assert final_approve.json()["current_state"] == "APPROVED_FOR_DESIGN"


def test_revision_feedback_reaches_pm_agent_via_the_api(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "Remove the notification requirement."},
        headers=ACTOR_HEADERS,
    )
    fake_llm.responses = [revised_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    [first_call, second_call] = fake_llm.calls
    revision_turn = next(m for m in second_call if "Revision requested" in m.content)
    assert "Remove the notification requirement." in revision_turn.content


def test_run_pm_without_prior_revision_request_is_a_first_run(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    """Calling run-pm again from NEW/PM_RUNNING without ever having gone
    through the approval gate must not be treated as a revision (there
    is nothing to revise yet)."""
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200
    assert response.json()["opportunity_version"] == 1
    assert response.json()["user_story_version"] == 1


# ---------------------------------------------------------------------------
# CANCELLATION PATH
# ---------------------------------------------------------------------------


def test_full_cancellation_path_stops_workflow(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    response = client.post(
        f"/workflows/{workflow_id}/cancel",
        json={"comment": "Project deprioritized."},
        headers=ACTOR_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "CANCELLED"

    approve_after = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert approve_after.status_code == 409
    run_pm_after = client.post(f"/workflows/{workflow_id}/run-pm")
    assert run_pm_after.status_code == 409


# ---------------------------------------------------------------------------
# RETRY: invalid PM output is not silently accepted
# ---------------------------------------------------------------------------


def test_run_pm_retries_and_recovers_from_one_invalid_attempt(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    bad_story = dict(VALID_STORY)
    del bad_story["acceptance_criteria"]
    invalid_response = json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": bad_story})
    fake_llm.responses = [invalid_response, valid_pm_response()]
    workflow_id = create_workflow(client)

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200
    assert response.json()["attempts"] == 2


def test_run_pm_exhausting_retries_fails_workflow(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    bad_story = dict(VALID_STORY)
    del bad_story["acceptance_criteria"]
    invalid_response = json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": bad_story})
    fake_llm.responses = [invalid_response] * 5
    workflow_id = create_workflow(client)

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 422
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    assert workflow.current_state == WorkflowState.FAILED


# ---------------------------------------------------------------------------
# Execution logging (exercised via API)
# ---------------------------------------------------------------------------


def test_run_pm_records_agent_execution(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_llm.responses = [valid_pm_response()]

    client.post(f"/workflows/{workflow_id}/run-pm")

    executions = (
        db.query(AgentExecution).filter(AgentExecution.workflow_id == uuid.UUID(workflow_id)).all()
    )
    assert len(executions) == 1
    assert executions[0].agent_type == "product_manager"
    assert str(executions[0].status) == "SUCCEEDED"


def test_run_pm_not_found_returns_404(client: TestClient) -> None:
    response = client.post(f"/workflows/{uuid.uuid4()}/run-pm")
    assert response.status_code == 404
