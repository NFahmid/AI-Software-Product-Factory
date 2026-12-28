"""HTTP-level tests for the graph-backed run-pm/run-design endpoints.

Complements tests/test_graph_orchestration.py (which exercises the
compiled graph directly) by proving the same behaviour holds through the
actual FastAPI routes: a workflow created via the API can be driven
run-pm -> pause at approval -> approve-product -> run-design ->
DESIGN_COMPLETE, entirely through HTTP, with the app's
``build_llm_provider()`` overridden to a ``FakeLLMProvider`` (as
tests/test_pm_run_endpoint.py already does) so no real LLM call is made.
"""

import json
import uuid
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.agents.design import DesignAgent
from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.api.main import app
from gtaf_factory.api.routes.workflows import get_design_agent_service, get_pm_agent_service
from gtaf_factory.database.models import Artefact, ArtefactType, Workflow, WorkflowState
from gtaf_factory.database.session import engine, get_db
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.pm.service import PMAgentService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_design_agent import valid_design

ACTOR_HEADERS = {"X-Actor-Id": "alex.reviewer@example.com"}

VALID_OPPORTUNITY = {
    "opportunity_id": "OPP-001",
    "title": "Automatic session rescheduling",
    "description": "Let users reschedule missed reading sessions instead of losing progress.",
    "target_users": ["registered readers"],
    "priority": "medium",
    "assumptions": ["Users prefer resuming over restarting."],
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
    ],
    "priority": "medium",
    "dependencies": [],
    "assumptions": ["Users have at least one future slot available."],
    "source_opportunity_ids": ["OPP-001"],
    "source_research_ids": [],
}


def valid_pm_response() -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": VALID_STORY})


def valid_design_response() -> str:
    content = valid_design()
    content["test_scenarios"][0]["acceptance_criteria_ref"] = VALID_STORY["acceptance_criteria"][0]
    content["test_scenarios"] = [content["test_scenarios"][0]]
    return json.dumps(content)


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
def fake_pm_llm() -> FakeLLMProvider:
    return FakeLLMProvider(responses=[])


@pytest.fixture()
def fake_design_llm() -> FakeLLMProvider:
    return FakeLLMProvider(responses=[])


@pytest.fixture()
def client(
    db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        yield db

    def override_get_pm_agent_service() -> PMAgentService:
        return PMAgentService(db, PMAgent(fake_pm_llm))

    def override_get_design_agent_service() -> DesignAgentService:
        return DesignAgentService(db, DesignAgent(fake_design_llm))

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_pm_agent_service] = override_get_pm_agent_service
    app.dependency_overrides[get_design_agent_service] = override_get_design_agent_service
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_pm_agent_service, None)
        app.dependency_overrides.pop(get_design_agent_service, None)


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
# Acceptance criterion: run PM -> pause at approval -> approve -> Design
# runs -> DESIGN_COMPLETE, through the graph, via the real HTTP API.
# ---------------------------------------------------------------------------


def test_full_pm_to_design_flow_through_the_api(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]

    run_pm_response = client.post(f"/workflows/{workflow_id}/run-pm")
    assert run_pm_response.status_code == 200
    assert run_pm_response.json()["current_state"] == "AWAITING_PRODUCT_APPROVAL"

    approve_response = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert approve_response.status_code == 200
    assert approve_response.json()["current_state"] == "APPROVED_FOR_DESIGN"

    fake_design_llm.responses = [valid_design_response()]
    run_design_response = client.post(f"/workflows/{workflow_id}/run-design")
    assert run_design_response.status_code == 200
    body = run_design_response.json()
    # The graph's own run_design -> check_design_ready edge does not fire
    # for the Command(goto="run_design") entry this route uses (a
    # confirmed LangGraph quirk — see run_design_agent's docstring in
    # api/routes/workflows.py); the route calls the readiness gate
    # directly after the graph call returns, so a full success reaches
    # READY_FOR_IMPLEMENTATION here, not the pre-gate DESIGN_COMPLETE.
    assert body["current_state"] == "READY_FOR_IMPLEMENTATION"
    assert uuid.UUID(body["design_artefact_id"])
    assert body["design_version"] == 1
    assert body["attempts"] == 1
    assert body["content"]["feature_overview"]
    story_artefact = (
        db.query(Artefact)
        .filter(
            Artefact.workflow_id == uuid.UUID(workflow_id),
            Artefact.type == ArtefactType.USER_STORY,
        )
        .one()
    )
    assert body["content"]["source_story_id"] == str(story_artefact.artefact_id)
    assert isinstance(body["markdown"], str)
    assert "# " in body["markdown"]
    story_title = VALID_STORY["title"]
    assert isinstance(story_title, str)
    assert story_title in body["markdown"]

    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION

    design_artefacts = (
        db.query(Artefact)
        .filter(
            Artefact.workflow_id == uuid.UUID(workflow_id), Artefact.type == ArtefactType.DESIGN
        )
        .all()
    )
    assert len(design_artefacts) == 1


def test_run_design_not_found_returns_404(client: TestClient) -> None:
    response = client.post(f"/workflows/{uuid.uuid4()}/run-design")
    assert response.status_code == 404


def test_run_design_before_approval_returns_409(
    client: TestClient, fake_pm_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    # Still AWAITING_PRODUCT_APPROVAL -- never approved.
    response = client.post(f"/workflows/{workflow_id}/run-design")
    assert response.status_code == 409


def test_run_design_exhausting_retries_returns_422_and_fails_workflow(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS)

    bad_design = valid_design()
    del bad_design["feature_overview"]
    fake_design_llm.responses = [json.dumps(bad_design)] * 5

    response = client.post(f"/workflows/{workflow_id}/run-design")

    assert response.status_code == 422
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    assert workflow.current_state == WorkflowState.FAILED


def test_run_design_readiness_gate_failure_returns_409_and_stays_design_complete(
    client: TestClient,
    db: Session,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves the route's own direct post-graph gate call (added because
    Command(goto="run_design") does not traverse the graph's run_design ->
    check_design_ready edge -- see run_design_agent's docstring in
    api/routes/workflows.py) surfaces a gate failure as a 409 and leaves
    the workflow at DESIGN_COMPLETE, not FAILED -- mirroring
    tests/test_graph_orchestration.py's equivalent coverage of the graph
    path. Forces the failure the same way that module does: corrupt the
    freshly persisted Design artefact's parent_ids (so the gate's
    parent-linkage check fails) inside a patched
    DesignReadinessService.advance_to_ready, run only once run_design has
    already succeeded and committed."""
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS)

    fake_design_llm.responses = [valid_design_response()]

    from gtaf_factory.orchestrator.design.readiness import DesignReadinessService

    real_advance_to_ready = DesignReadinessService.advance_to_ready

    def failing_advance_to_ready(self: DesignReadinessService, workflow_id: uuid.UUID):
        design_ref = next(
            a
            for a in self._artefacts.get_for_workflow(workflow_id)  # noqa: SLF001
            if a.type == ArtefactType.DESIGN
        )
        design = self._artefacts.get_latest_version(design_ref.artefact_id)  # noqa: SLF001
        design.parent_ids = []
        self._db.add(design)  # noqa: SLF001
        self._db.flush()  # noqa: SLF001
        return real_advance_to_ready(self, workflow_id)

    monkeypatch.setattr(DesignReadinessService, "advance_to_ready", failing_advance_to_ready)

    response = client.post(f"/workflows/{workflow_id}/run-design")

    assert response.status_code == 409
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE

    # The Design artefact generated by run_design was genuinely persisted
    # before the gate ran -- only the gate itself failed.
    design_artefacts = (
        db.query(Artefact)
        .filter(
            Artefact.workflow_id == uuid.UUID(workflow_id), Artefact.type == ArtefactType.DESIGN
        )
        .all()
    )
    assert len(design_artefacts) == 1


# ---------------------------------------------------------------------------
# Acceptance criterion: approve-product alone does not run Design
# (backward compatibility with the pre-Phase-2 contract).
# ---------------------------------------------------------------------------


def test_approve_product_alone_does_not_run_design(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")

    response = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )

    assert response.status_code == 200
    assert response.json()["current_state"] == "APPROVED_FOR_DESIGN"
    assert fake_design_llm.calls == []
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    assert workflow.current_state == WorkflowState.APPROVED_FOR_DESIGN


# ---------------------------------------------------------------------------
# Acceptance criterion: revision loop still works end-to-end through the
# graph-backed run-pm endpoint (mirrors the pre-Phase-2 revision test).
# ---------------------------------------------------------------------------


def test_revision_loop_through_graph_backed_run_pm(
    client: TestClient, db: Session, fake_pm_llm: FakeLLMProvider
) -> None:
    workflow_id = create_workflow(client)
    fake_pm_llm.responses = [valid_pm_response()]
    first = client.post(f"/workflows/{workflow_id}/run-pm").json()

    revision_response = client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "Tighten the acceptance criteria."},
        headers=ACTOR_HEADERS,
    )
    assert revision_response.status_code == 200
    assert revision_response.json()["current_state"] == "PM_RUNNING"

    revised_story = dict(
        VALID_STORY,
        acceptance_criteria=[
            "A missed session is automatically moved to the next available slot.",
            "No notification email is sent.",
        ],
    )
    fake_pm_llm.responses = [
        json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": revised_story})
    ]
    second_response = client.post(f"/workflows/{workflow_id}/run-pm")
    assert second_response.status_code == 200
    second = second_response.json()

    assert second["user_story_artefact_id"] == first["user_story_artefact_id"]
    assert second["user_story_version"] == first["user_story_version"] + 1
    assert second["current_state"] == "AWAITING_PRODUCT_APPROVAL"

    history = (
        db.query(Artefact)
        .filter(Artefact.artefact_id == uuid.UUID(second["user_story_artefact_id"]))
        .order_by(Artefact.version)
        .all()
    )
    assert [a.version for a in history] == [1, 2]

    final_approve = client.post(
        f"/workflows/{workflow_id}/approve-product", json={}, headers=ACTOR_HEADERS
    )
    assert final_approve.status_code == 200
    assert final_approve.json()["current_state"] == "APPROVED_FOR_DESIGN"
