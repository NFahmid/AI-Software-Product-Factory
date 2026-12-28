"""FR-19 category 12: invalid state transition.

Rejected, no change: a 409 with the uniform error body (``INVALID_WORKFLOW_STATE``, the workflow id
and its unchanged state), no approval row, no extra audit event, no new checkpoint. The last two
tests use two real database connections: a double approval at the same moment must record exactly
one approval.
"""

from __future__ import annotations

import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Approval, Checkpoint, Workflow, WorkflowState
from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from tests.failure_paths.conftest import HUMAN, audit_of, count, new_workflow, state_of
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_pm_run_endpoint import valid_pm_response


def untouched(db: Session, workflow_id: str) -> dict[str, int]:
    wid = uuid.UUID(workflow_id)
    return {
        "approvals": len(list(db.scalars(select(Approval).where(Approval.workflow_id == wid)))),
        "checkpoints": len(
            list(db.scalars(select(Checkpoint).where(Checkpoint.workflow_id == wid)))
        ),
        "audit": len(audit_of(db, workflow_id)),
        "artefacts": len(list(db.scalars(select(Artefact).where(Artefact.workflow_id == wid)))),
    }


def assert_refused(
    response: Any, db: Session, workflow_id: str, state: str, before: dict[str, int]
) -> None:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["category"] == "INVALID_WORKFLOW_STATE"
    assert error["workflow_id"] == workflow_id
    assert error["state"] == state  # the state it was in, unchanged
    assert state_of(db, workflow_id) == state
    assert untouched(db, workflow_id) == before


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("approve-product", {"comment": "ok"}),
        ("reject-product", {"comment": "no"}),
        ("request-product-revision", {"comment": "change it"}),
    ],
)
def test_a_product_decision_before_the_pm_has_run_is_refused(
    client: TestClient, db: Session, path: str, body: dict
) -> None:
    workflow_id = new_workflow(client)
    before = untouched(db, workflow_id)

    response = client.post(f"/workflows/{workflow_id}/{path}", json=body, headers=HUMAN)

    assert_refused(response, db, workflow_id, "NEW", before)


def test_a_second_approval_is_refused_and_records_nothing(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    first = client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=HUMAN)
    assert first.status_code == 200
    before = untouched(db, workflow_id)

    second = client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=HUMAN)

    assert_refused(second, db, workflow_id, "APPROVED_FOR_DESIGN", before)
    assert before["approvals"] == 1


def test_a_decision_on_a_cancelled_workflow_is_refused(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    assert (
        client.post(f"/workflows/{workflow_id}/cancel", json={}, headers=HUMAN).status_code == 200
    )
    before = untouched(db, workflow_id)

    for path, body in (
        ("approve-product", {"comment": "ok"}),
        ("reject-product", {"comment": "no"}),
        ("cancel", {"comment": "stop"}),
        ("request-product-revision", {"comment": "again"}),
    ):
        response = client.post(f"/workflows/{workflow_id}/{path}", json=body, headers=HUMAN)
        assert_refused(response, db, workflow_id, "CANCELLED", before)
    assert state_of(db, workflow_id) == "CANCELLED"


def test_running_the_pm_again_is_refused_and_does_not_call_the_model(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    calls = len(fake_llm.calls)
    before = untouched(db, workflow_id)

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert_refused(response, db, workflow_id, "AWAITING_PRODUCT_APPROVAL", before)
    assert len(fake_llm.calls) == calls  # no model call, no cost


def test_running_design_before_approval_is_refused_and_does_not_call_the_model(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    before = untouched(db, workflow_id)
    calls = len(fake_llm.calls)

    response = client.post(f"/workflows/{workflow_id}/run-design")

    assert_refused(response, db, workflow_id, "AWAITING_PRODUCT_APPROVAL", before)
    assert len(fake_llm.calls) == calls


def test_resuming_a_finished_workflow_is_refused(client: TestClient, db: Session) -> None:
    workflow_id = new_workflow(client)
    client.post(f"/workflows/{workflow_id}/cancel", json={}, headers=HUMAN)
    before = untouched(db, workflow_id)

    response = client.post(f"/workflows/{workflow_id}/resume")

    assert_refused(response, db, workflow_id, "CANCELLED", before)


def test_resolving_an_intervention_that_does_not_exist_is_refused(
    client: TestClient, db: Session
) -> None:
    workflow_id = new_workflow(client)
    before = untouched(db, workflow_id)

    response = client.post(
        f"/workflows/{workflow_id}/resolve-intervention",
        json={"decision": "grant_additional_iterations", "additional_iterations": 1},
        headers=HUMAN,
    )

    assert_refused(response, db, workflow_id, "NEW", before)


# ----- two real connections ----------------------------------------------------------------------


@pytest.fixture()
def committed_workflow() -> Any:
    """A workflow at AWAITING_PRODUCT_APPROVAL, committed for real; removed afterwards."""
    with Session(engine) as setup:
        workflow = Workflow(
            name="concurrency",
            created_by="test",
            current_state=WorkflowState.AWAITING_PRODUCT_APPROVAL,
        )
        setup.add(workflow)
        setup.commit()
        workflow_id = workflow.workflow_id
    try:
        yield workflow_id
    finally:
        with Session(engine) as cleanup:
            for model in (Approval, Checkpoint, AuditEvent):
                cleanup.execute(delete(model).where(model.workflow_id == workflow_id))
            cleanup.execute(delete(Workflow).where(Workflow.workflow_id == workflow_id))
            cleanup.commit()


def approvals(workflow_id: uuid.UUID) -> int:
    with Session(engine) as check:
        return count_where(check, workflow_id)


def count_where(db: Session, workflow_id: uuid.UUID) -> int:
    return len(list(db.scalars(select(Approval).where(Approval.workflow_id == workflow_id))))


def test_a_stale_second_decision_is_refused_after_the_first_committed(
    committed_workflow: uuid.UUID,
) -> None:
    second = Session(engine)
    first = Session(engine)
    try:
        stale = second.get(Workflow, committed_workflow)  # the second request has read the state
        assert stale is not None and stale.current_state is WorkflowState.AWAITING_PRODUCT_APPROVAL
        WorkflowService(first).approve_product(committed_workflow, approved_by="First Human")
        first.commit()

        with pytest.raises(InvalidWorkflowOperationError):
            WorkflowService(second).approve_product(committed_workflow, approved_by="Second Human")
        second.rollback()
    finally:
        first.close()
        second.close()

    assert approvals(committed_workflow) == 1


def test_two_approvals_at_the_same_moment_record_exactly_one(
    committed_workflow: uuid.UUID,
) -> None:
    first_holds_the_lock = threading.Event()
    release_first = threading.Event()
    results: dict[str, str] = {}

    def first_request() -> None:
        with Session(engine) as session:
            WorkflowService(session).approve_product(committed_workflow, approved_by="First Human")
            first_holds_the_lock.set()  # transition done, not yet committed: the row is locked
            release_first.wait(timeout=10)
            session.commit()
            results["first"] = "approved"

    def second_request() -> None:
        first_holds_the_lock.wait(timeout=10)
        with Session(engine) as session:
            try:
                WorkflowService(session).approve_product(
                    committed_workflow, approved_by="Second Human"
                )
                session.commit()
                results["second"] = "approved"
            except InvalidWorkflowOperationError:
                session.rollback()
                results["second"] = "refused"

    t1 = threading.Thread(target=first_request)
    t2 = threading.Thread(target=second_request)
    t1.start()
    t2.start()
    first_holds_the_lock.wait(timeout=10)
    t2.join(timeout=1.0)
    assert t2.is_alive(), "the second request should be waiting on the first one's lock"
    release_first.set()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert results == {"first": "approved", "second": "refused"}
    assert approvals(committed_workflow) == 1
    with Session(engine) as check:
        assert check.get(Workflow, committed_workflow).current_state is (  # type: ignore[union-attr]
            WorkflowState.APPROVED_FOR_DESIGN
        )
        assert count(check, Approval) >= 1
