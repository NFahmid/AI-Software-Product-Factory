"""Tests for the workflow state machine.

Runs against the real PostgreSQL database (see tests/test_models.py's
docstring for the rationale), with each test isolated in a rolled-back
transaction/savepoint.
"""

from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.state_machine import (
    ALLOWED_TRANSITIONS,
    InvalidWorkflowTransitionError,
    WorkflowStateMachine,
)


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
def machine() -> WorkflowStateMachine:
    return WorkflowStateMachine()


def make_workflow(db: Session, **overrides) -> Workflow:
    defaults = {"name": "Test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    return workflow


# ---------------------------------------------------------------------------
# Valid transitions: the full happy-path pipeline, one hop at a time.
# ---------------------------------------------------------------------------

VALID_TRANSITIONS = [
    (WorkflowState.NEW, WorkflowState.PM_RUNNING),
    (WorkflowState.PM_RUNNING, WorkflowState.AWAITING_PRODUCT_APPROVAL),
    (WorkflowState.AWAITING_PRODUCT_APPROVAL, WorkflowState.APPROVED_FOR_DESIGN),
    (WorkflowState.AWAITING_PRODUCT_APPROVAL, WorkflowState.PRODUCT_REJECTED),
    (WorkflowState.AWAITING_PRODUCT_APPROVAL, WorkflowState.PM_RUNNING),
    (WorkflowState.APPROVED_FOR_DESIGN, WorkflowState.DESIGN_RUNNING),
    (WorkflowState.DESIGN_RUNNING, WorkflowState.DESIGN_COMPLETE),
    (WorkflowState.DESIGN_COMPLETE, WorkflowState.READY_FOR_IMPLEMENTATION),
    (WorkflowState.READY_FOR_IMPLEMENTATION, WorkflowState.ENGINEERING_RUNNING),
    (WorkflowState.ENGINEERING_RUNNING, WorkflowState.CI_RUNNING),
    # CI_RUNNING -> REVIEW_RUNNING and REVIEW_RUNNING -> REVIEW_PASSED are in the table too but
    # are guarded by the CI gate: they need a passing CI result for the current
    # iteration, so they are exercised in tests/orchestrator/test_ci_gate_guard.py instead.
    (WorkflowState.CI_RUNNING, WorkflowState.CHANGES_REQUIRED),
    (WorkflowState.REVIEW_RUNNING, WorkflowState.CHANGES_REQUIRED),
    (WorkflowState.CHANGES_REQUIRED, WorkflowState.ENGINEERING_RUNNING),
    (WorkflowState.REVIEW_PASSED, WorkflowState.DRAFT_MR_CREATED),
    (WorkflowState.DRAFT_MR_CREATED, WorkflowState.AWAITING_HUMAN_REVIEW),
]


def test_valid_transition_can_be_queried_back_after_commit(db, machine):
    for from_state, to_state in VALID_TRANSITIONS:
        workflow = make_workflow(db, current_state=from_state)
        workflow_id = workflow.workflow_id

        machine.transition(db, workflow, to_state)
        db.commit()

        reloaded = db.get(Workflow, workflow_id)
        assert reloaded is not None
        assert reloaded.current_state == to_state


# ---------------------------------------------------------------------------
# Invalid transitions.
# ---------------------------------------------------------------------------

INVALID_TRANSITIONS = [
    (WorkflowState.NEW, WorkflowState.DESIGN_RUNNING),
    (WorkflowState.NEW, WorkflowState.ENGINEERING_RUNNING),
    (WorkflowState.PM_RUNNING, WorkflowState.ENGINEERING_RUNNING),
    (WorkflowState.PM_RUNNING, WorkflowState.DESIGN_RUNNING),
    (WorkflowState.DESIGN_COMPLETE, WorkflowState.REVIEW_RUNNING),
    (WorkflowState.CI_RUNNING, WorkflowState.DRAFT_MR_CREATED),
    (WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.PM_RUNNING),
    (WorkflowState.REVIEW_PASSED, WorkflowState.ENGINEERING_RUNNING),
]


def test_invalid_transition_raises(db, machine):
    for from_state, to_state in INVALID_TRANSITIONS:
        workflow = make_workflow(db, current_state=from_state)

        with pytest.raises(InvalidWorkflowTransitionError) as excinfo:
            machine.transition(db, workflow, to_state)

        assert excinfo.value.current_state == from_state
        assert excinfo.value.target_state == to_state
        assert excinfo.value.workflow_id == workflow.workflow_id
        assert str(from_state) in str(excinfo.value)
        assert str(to_state) in str(excinfo.value)


def test_invalid_transition_does_not_mutate_workflow(db, machine):
    for from_state, to_state in INVALID_TRANSITIONS:
        workflow = make_workflow(db, current_state=from_state)

        with pytest.raises(InvalidWorkflowTransitionError):
            machine.transition(db, workflow, to_state)

        assert workflow.current_state == from_state


def test_invalid_transition_does_not_persist(db: Session, machine: WorkflowStateMachine) -> None:
    workflow = make_workflow(db, current_state=WorkflowState.PM_RUNNING)
    workflow_id = workflow.workflow_id
    db.commit()

    with pytest.raises(InvalidWorkflowTransitionError):
        machine.transition(db, workflow, WorkflowState.ENGINEERING_RUNNING)
    db.rollback()

    reloaded = db.get(Workflow, workflow_id)
    assert reloaded is not None
    assert reloaded.current_state == WorkflowState.PM_RUNNING


def test_can_transition_does_not_mutate_or_require_db(machine: WorkflowStateMachine) -> None:
    assert machine.can_transition(WorkflowState.NEW, WorkflowState.PM_RUNNING) is True
    assert machine.can_transition(WorkflowState.NEW, WorkflowState.ENGINEERING_RUNNING) is False


# ---------------------------------------------------------------------------
# Cancellation: explicit per-state, not a wildcard.
# ---------------------------------------------------------------------------

CANCELLABLE_STATES = [
    WorkflowState.NEW,
    WorkflowState.PM_RUNNING,
    WorkflowState.AWAITING_PRODUCT_APPROVAL,
    WorkflowState.APPROVED_FOR_DESIGN,
    WorkflowState.DESIGN_RUNNING,
    WorkflowState.DESIGN_COMPLETE,
    WorkflowState.READY_FOR_IMPLEMENTATION,
    WorkflowState.ENGINEERING_RUNNING,
    WorkflowState.CI_RUNNING,
    WorkflowState.REVIEW_RUNNING,
    WorkflowState.CHANGES_REQUIRED,
    WorkflowState.REVIEW_PASSED,
    WorkflowState.DRAFT_MR_CREATED,
]


def test_cancellation_is_explicit_and_succeeds(db, machine):
    for from_state in CANCELLABLE_STATES:
        workflow = make_workflow(db, current_state=from_state)

        result = machine.transition(db, workflow, WorkflowState.CANCELLED)

        assert result.current_state == WorkflowState.CANCELLED


@pytest.mark.parametrize(
    "terminal_state",
    [
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
        WorkflowState.CANCELLED,
        WorkflowState.FAILED,
    ],
)
def test_terminal_states_have_no_outgoing_transitions(
    db: Session, machine: WorkflowStateMachine, terminal_state: WorkflowState
) -> None:
    workflow = make_workflow(db, current_state=terminal_state)

    for target in WorkflowState:
        if target == terminal_state:
            continue
        with pytest.raises(InvalidWorkflowTransitionError):
            machine.transition(db, workflow, target)
        assert workflow.current_state == terminal_state


# ---------------------------------------------------------------------------
# Failure transitions: reachable only from active, system/agent-driven states.
# ---------------------------------------------------------------------------

FAILABLE_STATES = [
    WorkflowState.PM_RUNNING,
    WorkflowState.DESIGN_RUNNING,
    WorkflowState.ENGINEERING_RUNNING,
    WorkflowState.CI_RUNNING,
    WorkflowState.REVIEW_RUNNING,
    WorkflowState.CHANGES_REQUIRED,
]


def test_failure_transition_succeeds_from_active_states(db, machine):
    for from_state in FAILABLE_STATES:
        workflow = make_workflow(db, current_state=from_state)

        result = machine.transition(db, workflow, WorkflowState.FAILED)

        assert result.current_state == WorkflowState.FAILED


def test_failure_transition_rejected_outside_active_states(db, machine):
    for from_state in [s for s in WorkflowState if s not in FAILABLE_STATES]:
        workflow = make_workflow(db, current_state=from_state)

        with pytest.raises(InvalidWorkflowTransitionError):
            machine.transition(db, workflow, WorkflowState.FAILED)


# ---------------------------------------------------------------------------
# Transition-map completeness / consistency matrix.
# ---------------------------------------------------------------------------


def test_every_workflow_state_has_a_transition_map_entry() -> None:
    for state in WorkflowState:
        assert state in ALLOWED_TRANSITIONS, f"{state} missing from ALLOWED_TRANSITIONS"


def test_transition_map_has_no_states_outside_the_enum() -> None:
    for state in ALLOWED_TRANSITIONS:
        assert isinstance(state, WorkflowState)


def test_every_transition_target_is_a_valid_workflow_state() -> None:
    for state, targets in ALLOWED_TRANSITIONS.items():
        for target in targets:
            assert isinstance(target, WorkflowState), (
                f"{state} declares a non-WorkflowState target: {target!r}"
            )


def test_no_state_transitions_to_itself() -> None:
    for state, targets in ALLOWED_TRANSITIONS.items():
        assert state not in targets, f"{state} has a self-transition, which is not allowed"


def test_terminal_states_declare_no_targets() -> None:
    for terminal in (
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
        WorkflowState.CANCELLED,
        WorkflowState.FAILED,
        WorkflowState.PRODUCT_REJECTED,
    ):
        assert ALLOWED_TRANSITIONS[terminal] == frozenset()


def test_every_non_terminal_state_can_reach_a_terminal_state() -> None:
    terminal_states = {
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
        WorkflowState.CANCELLED,
        WorkflowState.FAILED,
        WorkflowState.PRODUCT_REJECTED,
    }

    def reaches_terminal(start: WorkflowState, visited: set[WorkflowState]) -> bool:
        if start in terminal_states:
            return True
        if start in visited:
            return False
        visited.add(start)
        return any(reaches_terminal(target, visited) for target in ALLOWED_TRANSITIONS[start])

    for state in WorkflowState:
        assert reaches_terminal(state, set()), f"{state} cannot reach any terminal state"


# ---------------------------------------------------------------------------
# Audit-hook mechanism (state_machine.audit wires AuditEvent recording into it).
# ---------------------------------------------------------------------------


def test_transition_notifies_registered_listeners(db: Session) -> None:
    recorded: list[tuple[WorkflowState, WorkflowState]] = []

    def listener(workflow: Workflow, from_state: WorkflowState, to_state: WorkflowState) -> None:
        recorded.append((from_state, to_state))

    machine = WorkflowStateMachine(listeners=[listener])
    workflow = make_workflow(db, current_state=WorkflowState.NEW)

    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    assert recorded == [(WorkflowState.NEW, WorkflowState.PM_RUNNING)]


def test_invalid_transition_does_not_notify_listeners(db: Session) -> None:
    recorded: list[tuple[WorkflowState, WorkflowState]] = []
    machine = WorkflowStateMachine(listeners=[lambda w, f, t: recorded.append((f, t))])
    workflow = make_workflow(db, current_state=WorkflowState.PM_RUNNING)

    with pytest.raises(InvalidWorkflowTransitionError):
        machine.transition(db, workflow, WorkflowState.ENGINEERING_RUNNING)

    assert recorded == []
