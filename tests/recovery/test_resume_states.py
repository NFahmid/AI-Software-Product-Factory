"""``resume_workflow`` in every state: finished workflows are refused with no change.

The finished states, the wait for a human decision and a failed workflow without an engineering run
are refused (409) and nothing is written. Every other state is accepted; that includes the three
stages that run for a long time, where "accepted" does not yet mean "checked that the run is dead"
(a known gap).
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import AuditEvent, Checkpoint, Workflow, WorkflowState
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from tests.policy_support import make_engine

REFUSED = {
    WorkflowState.PRODUCT_REJECTED,
    WorkflowState.DRAFT_MR_CREATED,
    WorkflowState.AWAITING_HUMAN_REVIEW,
    WorkflowState.MR_MERGED,
    WorkflowState.MR_CLOSED,
    WorkflowState.HUMAN_INTERVENTION_REQUIRED,
    WorkflowState.FAILED,
    WorkflowState.CANCELLED,
}
LONG_RUNNING = {
    WorkflowState.ENGINEERING_RUNNING,
    WorkflowState.CI_RUNNING,
    WorkflowState.REVIEW_RUNNING,
}


def workflow_in(db: Session, state: WorkflowState) -> Workflow:
    workflow = Workflow(name="resume matrix", created_by="test", current_state=state)
    db.add(workflow)
    db.flush()
    CheckpointService(db).create(workflow.workflow_id, state=state)
    db.flush()
    return workflow


def written(db: Session, workflow: Workflow) -> tuple[int, int]:
    audit = db.scalar(select(func.count()).where(AuditEvent.workflow_id == workflow.workflow_id))
    checkpoints = db.scalar(
        select(func.count()).where(Checkpoint.workflow_id == workflow.workflow_id)
    )
    return audit or 0, checkpoints or 0


@pytest.mark.parametrize("state", sorted(REFUSED, key=str))
def test_a_finished_or_waiting_workflow_is_refused_and_nothing_is_written(
    db: Session, state: WorkflowState
) -> None:
    workflow = workflow_in(db, state)
    before = written(db, workflow)

    with pytest.raises(InvalidWorkflowOperationError):
        WorkflowService(db).resume_workflow(workflow.workflow_id, policy=make_engine())

    db.refresh(workflow)
    assert workflow.current_state is state and written(db, workflow) == before


@pytest.mark.parametrize("state", sorted(set(WorkflowState) - REFUSED - LONG_RUNNING, key=str))
def test_a_workflow_waiting_between_stages_is_accepted_and_the_state_is_unchanged(
    db: Session, state: WorkflowState
) -> None:
    workflow = workflow_in(db, state)

    detail = WorkflowService(db).resume_workflow(workflow.workflow_id, policy=make_engine())

    assert detail.workflow.current_state is state


@pytest.mark.parametrize("state", sorted(LONG_RUNNING, key=str))
def test_the_long_running_states_are_accepted_without_checking_the_run_is_dead(
    db: Session, state: WorkflowState
) -> None:
    """The gap: a fresh run and a dead run are indistinguishable to ``resume`` for these states.
    Asserted as it is today; closing it needs the decision described in the report."""
    workflow = workflow_in(db, state)

    detail = WorkflowService(db).resume_workflow(workflow.workflow_id, policy=make_engine())

    assert detail.workflow.current_state is state
