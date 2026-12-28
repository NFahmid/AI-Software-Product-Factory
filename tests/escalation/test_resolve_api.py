"""``POST /workflows/{id}/resolve-intervention`` and what ``GET /workflows/{id}`` shows of an
escalation. Real database and state machine; the escalation itself is produced by the real review
step (fake Reviewer model), so the report in the response is a real one."""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.database.models import WorkflowState
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.review import ReviewStepService
from gtaf_factory.orchestrator.state_machine.intervention import base_iteration_limit
from tests.escalation.support import HUMAN, make_workflow
from tests.review.support import ReviewWorld, dumps, findings, issue, not_met

HEADERS = {"X-Actor-Id": HUMAN}
HIR = WorkflowState.HUMAN_INTERVENTION_REQUIRED
LIMIT = base_iteration_limit()  # policies/retry_policy.yaml: review_loop (the one source)


def escalated_world(db: Session) -> ReviewWorld:
    """A workflow the Reviewer has just handed to a human (decision ``failed``)."""
    world = ReviewWorld(db)
    answer = findings(
        "failed",
        criteria_results=[not_met(1), not_met(2), not_met(3)],
        blocking_issues=[issue("B1", description="The change is unrelated to the story.")],
    )
    service, _fake, _source = world.service([dumps(answer)])
    ReviewStepService(db, service, sleep=lambda _s: None).run(world.workflow_id)
    db.refresh(world.workflow)
    assert world.workflow.current_state is HIR
    return world


def url(workflow_id: uuid.UUID) -> str:
    return f"/workflows/{workflow_id}/resolve-intervention"


# ----- GET: the report and the limit are visible ----------------------------------------------


def test_get_shows_the_report_and_where_the_workflow_stands_against_its_limit(
    client: TestClient, db: Session
) -> None:
    world = escalated_world(db)

    body = client.get(f"/workflows/{world.workflow_id}").json()

    assert body["current_state"] == "HUMAN_INTERVENTION_REQUIRED"
    assert body["iteration_limit"] == {
        "iteration_count": 0,
        "max_engineering_iterations": LIMIT,
        "granted_iterations": 0,
        "allowed_iterations": LIMIT,
        "limit_reached": False,
    }
    escalation = body["escalation"]
    assert escalation["route"] == "escalated"
    assert escalation["reason"] == "reviewer_requested_intervention"
    assert escalation["outcome"] == "human_intervention_required"
    assert escalation["report"]["schema_version"] == "escalation-report/1"
    assert [i["id"] for i in escalation["report"]["unresolved_blocking_issues"]] == ["B1"]
    assert any(a["type"] == "ESCALATION_REPORT" for a in body["artefacts"])


def test_get_of_a_technical_failure_carries_no_escalation(client: TestClient, db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.FAILED, iteration_count=1)

    body = client.get(f"/workflows/{workflow.workflow_id}").json()

    assert body["current_state"] == "FAILED" and body["escalation"] is None
    assert body["iteration_limit"]["iteration_count"] == 1


# ----- who may call it ------------------------------------------------------------------------


def test_an_unauthenticated_caller_is_refused(client: TestClient, db: Session) -> None:
    world = escalated_world(db)

    response = client.post(url(world.workflow_id), json={"decision": "cancel"})

    assert response.status_code == 401
    db.refresh(world.workflow)
    assert world.workflow.current_state is HIR


def test_an_agent_or_the_orchestrator_is_refused(client, db):
    for actor in ["orchestrator", "reviewer", "engineer", "system", "agent:engineer", "bot:ci"]:
        world = escalated_world(db)

        response = client.post(
            url(world.workflow_id), json={"decision": "cancel"}, headers={"X-Actor-Id": actor}
        )

        assert response.status_code == 403
        db.refresh(world.workflow)
        assert world.workflow.current_state is HIR
        assert db.query(Approval).filter_by(workflow_id=world.workflow_id).count() == 0


def test_the_identity_comes_from_the_header_never_the_body(client: TestClient, db: Session) -> None:
    world = escalated_world(db)

    response = client.post(
        url(world.workflow_id),
        json={"decision": "cancel", "approved_by": "someone.else@example.com", "actor_id": "x"},
        headers=HEADERS,
    )

    assert response.status_code == 200 and response.json()["resolved_by"] == HUMAN


# ----- the three decisions --------------------------------------------------------------------


def test_cancel(client: TestClient, db: Session) -> None:
    world = escalated_world(db)

    response = client.post(
        url(world.workflow_id),
        json={"decision": "cancel", "comment": "not worth it"},
        headers=HEADERS,
    )

    body = response.json()
    assert response.status_code == 200 and body["current_state"] == "CANCELLED"
    assert body["decision"] == "cancel" and body["granted_iterations"] is None
    approval = db.get(Approval, uuid.UUID(body["approval_id"]))
    assert approval is not None
    assert (approval.approval_type, approval.decision) == (
        ApprovalType.INTERVENTION_RESOLUTION,
        ApprovalDecision.CANCELLED,
    )
    assert (approval.approved_by, approval.comment) == (HUMAN, "not worth it")
    assert body["resolved_at"] is not None


def test_mark_failed(client: TestClient, db: Session) -> None:
    world = escalated_world(db)

    response = client.post(
        url(world.workflow_id), json={"decision": "mark_failed"}, headers=HEADERS
    )

    assert response.status_code == 200 and response.json()["current_state"] == "FAILED"
    approval = db.query(Approval).filter_by(workflow_id=world.workflow_id).one()
    assert approval.decision is ApprovalDecision.REJECTED


def test_a_grant_raises_this_workflows_allowance_and_sends_it_back_for_a_run(
    client: TestClient, db: Session
) -> None:
    world = escalated_world(db)

    response = client.post(
        url(world.workflow_id),
        json={"decision": "grant_additional_iterations", "additional_iterations": 1},
        headers=HEADERS,
    )

    body = response.json()
    assert response.status_code == 200
    assert body["current_state"] == "CHANGES_REQUIRED" and body["granted_iterations"] == 1
    assert body["iteration_limit"]["granted_iterations"] == 1
    assert body["iteration_limit"]["allowed_iterations"] == LIMIT + 1
    assert (
        body["iteration_limit"]["max_engineering_iterations"] == LIMIT
    )  # the global value is untouched
    events = {e.event_type for e in AuditService(db).list_for_workflow(world.workflow_id)}
    assert {AuditEventType.INTERVENTION_RESOLVED, AuditEventType.ITERATIONS_GRANTED} <= events


def test_a_grant_without_a_number_gives_two(client: TestClient, db: Session) -> None:
    world = escalated_world(db)

    body = client.post(
        url(world.workflow_id), json={"decision": "grant_additional_iterations"}, headers=HEADERS
    ).json()

    assert body["granted_iterations"] == 2
    assert body["iteration_limit"]["allowed_iterations"] == LIMIT + 2


def test_a_grant_outside_one_to_the_ceiling_is_refused(client, db):
    for count in [0, -1, 3, 50]:
        world = escalated_world(db)

        response = client.post(
            url(world.workflow_id),
            json={"decision": "grant_additional_iterations", "additional_iterations": count},
            headers=HEADERS,
        )

        assert response.status_code == 422
        db.refresh(world.workflow)
        assert world.workflow.current_state is HIR and world.workflow.granted_iterations == 0


def test_the_decision_is_an_enum_not_free_text(client: TestClient, db: Session) -> None:
    world = escalated_world(db)

    for decision in ("yes please", "approve", "GRANT_ADDITIONAL_ITERATIONS", ""):
        response = client.post(url(world.workflow_id), json={"decision": decision}, headers=HEADERS)
        assert response.status_code == 422
    assert client.post(url(world.workflow_id), json={}, headers=HEADERS).status_code == 422


# ----- the other endpoints do not move an escalated workflow ----------------------------------


def test_a_workflow_that_is_not_waiting_is_a_conflict(client: TestClient, db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.CI_RUNNING)

    response = client.post(url(workflow.workflow_id), json={"decision": "cancel"}, headers=HEADERS)

    assert response.status_code == 409


def test_an_unknown_workflow_is_a_404(client: TestClient) -> None:
    response = client.post(url(uuid.uuid4()), json={"decision": "cancel"}, headers=HEADERS)

    assert response.status_code == 404


def test_the_generic_resume_does_not_leave_the_escalated_state(
    client: TestClient, db: Session
) -> None:
    world = escalated_world(db)

    response = client.post(f"/workflows/{world.workflow_id}/resume")

    assert response.status_code == 409
    assert "resolve-intervention" in response.json()["detail"]
    db.refresh(world.workflow)
    assert world.workflow.current_state is HIR


def test_the_generic_cancel_does_not_leave_the_escalated_state_either(
    client: TestClient, db: Session
) -> None:
    world = escalated_world(db)

    response = client.post(
        f"/workflows/{world.workflow_id}/cancel", json={"comment": "x"}, headers=HEADERS
    )

    assert response.status_code == 409 and "resolve-intervention" in response.json()["detail"]
    db.refresh(world.workflow)
    assert world.workflow.current_state is HIR


def test_a_resolution_is_one_use(client: TestClient, db: Session) -> None:
    world = escalated_world(db)
    first = client.post(url(world.workflow_id), json={"decision": "cancel"}, headers=HEADERS)
    second = client.post(url(world.workflow_id), json={"decision": "mark_failed"}, headers=HEADERS)

    assert first.status_code == 200 and second.status_code == 409
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.CANCELLED
