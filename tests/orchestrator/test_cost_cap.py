"""The per-workflow cost cap and a person's grant (red-team fixes). Throwaway database only."""

from __future__ import annotations

from collections.abc import Generator
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow, WorkflowState
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.approval import Approval, ApprovalType
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.costs import cap as cost_cap
from gtaf_factory.orchestrator.transient import paused_stage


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


def workflow_that_spent(db: Session, dollars: str) -> Workflow:
    workflow = Workflow(name="cost cap", created_by="human")
    workflow.current_state = WorkflowState.CHANGES_REQUIRED
    db.add(workflow)
    db.flush()
    db.add(
        AgentExecution(
            workflow_id=workflow.workflow_id,
            agent_type="engineer",
            status=AgentExecutionStatus.SUCCEEDED,
            estimated_cost=Decimal(dollars),
        )
    )
    db.flush()
    return workflow


def test_under_the_cap_nothing_happens(db: Session) -> None:
    workflow = workflow_that_spent(db, "1.20")
    cost_cap.check(db, workflow.workflow_id)  # does not raise
    assert cost_cap.status(db, workflow.workflow_id, base_cap_usd=5).reached is False


def test_at_the_cap_the_workflow_stops_counting_the_run_in_flight(db: Session) -> None:
    workflow = workflow_that_spent(db, "4.50")
    with pytest.raises(cost_cap.CostCapReachedError) as exc:
        cost_cap.check(db, workflow.workflow_id, in_flight_usd=Decimal("0.60"))
    assert exc.value.status.spent_usd == pytest.approx(5.10)
    assert "a person must add more" in str(exc.value)


def test_a_cap_of_zero_means_no_cap(db: Session) -> None:
    workflow = workflow_that_spent(db, "999")
    assert cost_cap.status(db, workflow.workflow_id, base_cap_usd=0).reached is False


def test_the_pause_keeps_the_state_and_is_resumable(db: Session) -> None:
    workflow = workflow_that_spent(db, "6")
    reached = cost_cap.status(db, workflow.workflow_id)
    cost_cap.pause(db, workflow, "engineering", reached)
    db.flush()
    assert workflow.current_state is WorkflowState.CHANGES_REQUIRED
    pause = paused_stage(db, workflow.workflow_id)
    assert pause is not None and pause["cost_cap"] is True
    assert pause["failure_category"] == cost_cap.COST_CAP_CATEGORY


def test_a_grant_raises_the_cap_and_is_an_approval(db: Session) -> None:
    workflow = workflow_that_spent(db, "6")
    approval = cost_cap.grant(db, workflow.workflow_id, amount_usd=5, granted_by="reviewer-a")
    assert isinstance(approval, Approval) and approval.approval_type is ApprovalType.COST_GRANT
    assert workflow.cost_cap_granted_usd == 5
    cost_cap.check(db, workflow.workflow_id)  # $6 of $10: goes on


@pytest.mark.parametrize("amount", [0, -1, 101])
def test_a_grant_out_of_range_is_refused(db: Session, amount: float) -> None:
    workflow = workflow_that_spent(db, "6")
    with pytest.raises(ValueError):
        cost_cap.grant(db, workflow.workflow_id, amount_usd=amount, granted_by="reviewer-a")
