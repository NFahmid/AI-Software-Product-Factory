"""The whole transition table, walked: every pair of states, not just the ones someone thought of.

* every pair that is not in ``ALLOWED_TRANSITIONS`` is refused and leaves the workflow untouched;
* every allowed pair is accepted (the few that carry an extra guard are listed and tested in
  ``tests/escalation`` and ``tests/validation_engine``);
* only ``orchestrator/state_machine/machine.py`` ever assigns a workflow's state.

Real PostgreSQL, one rolled-back transaction.
"""

from __future__ import annotations

import ast
import itertools
from collections import deque
from collections.abc import Generator
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.ci.gate_guard import CI_GATED_STATES
from gtaf_factory.orchestrator.state_machine import (
    ALLOWED_TRANSITIONS,
    InvalidWorkflowTransitionError,
    WorkflowStateMachine,
)

ROOT = Path(__file__).resolve().parents[1]
ALL_STATES = list(WorkflowState)

#: Allowed edges that carry an additional guard beyond the table (tested where the guard lives).
GUARDED = {
    (a, b)
    for a, targets in ALLOWED_TRANSITIONS.items()
    for b in targets
    if b in CI_GATED_STATES
    or WorkflowState.HUMAN_INTERVENTION_REQUIRED in (a, b)
    or (a, b) == (WorkflowState.CHANGES_REQUIRED, WorkflowState.ENGINEERING_RUNNING)
    or (a, b) == (WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.CHANGES_REQUIRED)
    or (a is WorkflowState.AWAITING_CHANGE_APPROVAL and b is not WorkflowState.CANCELLED)
}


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


def workflow_in(db: Session, state: WorkflowState) -> Workflow:
    workflow = Workflow(name="table walk", created_by="test", current_state=state)
    db.add(workflow)
    db.flush()
    return workflow


def test_the_table_has_a_row_for_every_state_and_every_state_can_be_reached() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(ALL_STATES)
    seen, queue = {WorkflowState.NEW}, deque([WorkflowState.NEW])
    while queue:
        for target in ALLOWED_TRANSITIONS[queue.popleft()]:
            if target not in seen:
                seen.add(target)
                queue.append(target)
    assert seen == set(ALL_STATES)  # nothing in the enum is dead


def test_can_transition_agrees_with_the_table_for_every_pair() -> None:
    machine = WorkflowStateMachine()
    for a, b in itertools.product(ALL_STATES, ALL_STATES):
        assert machine.can_transition(a, b) is (b in ALLOWED_TRANSITIONS[a]), (a, b)


def test_every_pair_the_table_does_not_allow_is_refused_and_changes_nothing(db: Session) -> None:
    machine = WorkflowStateMachine()
    refused = 0
    for a, b in itertools.product(ALL_STATES, ALL_STATES):
        if b in ALLOWED_TRANSITIONS[a]:
            continue
        workflow = workflow_in(db, a)
        with pytest.raises(InvalidWorkflowTransitionError):
            machine.transition(db, workflow, b)
        db.refresh(workflow)
        assert workflow.current_state is a, (a, b)
        refused += 1
    assert refused == len(ALL_STATES) ** 2 - sum(len(t) for t in ALLOWED_TRANSITIONS.values())


def test_every_allowed_pair_without_an_extra_guard_is_accepted(db: Session) -> None:
    seen = []
    machine = WorkflowStateMachine()
    machine.add_listener(lambda workflow, old, new: seen.append((old, new)))
    for a, targets in ALLOWED_TRANSITIONS.items():
        for b in sorted(targets):
            if (a, b) in GUARDED:
                continue
            workflow = workflow_in(db, a)
            machine.transition(db, workflow, b)
            db.refresh(workflow)
            assert workflow.current_state is b, (a, b)
    accepted = {(a, b) for a, t in ALLOWED_TRANSITIONS.items() for b in t} - GUARDED
    assert set(seen) == accepted  # each accepted move was announced (and so audited) once


def test_the_guarded_edges_are_exactly_the_documented_ones() -> None:
    assert GUARDED == {
        (WorkflowState.CI_RUNNING, WorkflowState.REVIEW_RUNNING),
        (WorkflowState.REVIEW_RUNNING, WorkflowState.REVIEW_PASSED),
        (WorkflowState.REVIEW_RUNNING, WorkflowState.HUMAN_INTERVENTION_REQUIRED),
        (WorkflowState.CHANGES_REQUIRED, WorkflowState.HUMAN_INTERVENTION_REQUIRED),
        (WorkflowState.CHANGES_REQUIRED, WorkflowState.ENGINEERING_RUNNING),
        (WorkflowState.HUMAN_INTERVENTION_REQUIRED, WorkflowState.CHANGES_REQUIRED),
        (WorkflowState.HUMAN_INTERVENTION_REQUIRED, WorkflowState.FAILED),
        (WorkflowState.HUMAN_INTERVENTION_REQUIRED, WorkflowState.CANCELLED),
        # a revision round needs a person's unused MR_REVISION_REQUEST approval
        (WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.CHANGES_REQUIRED),
        # a risky change set is left only through a person's CHANGE_SET_APPROVAL
        (WorkflowState.AWAITING_CHANGE_APPROVAL, WorkflowState.CI_RUNNING),
        (WorkflowState.AWAITING_CHANGE_APPROVAL, WorkflowState.CHANGES_REQUIRED),
    }


def test_finished_states_have_no_way_out() -> None:
    for state in (
        WorkflowState.PRODUCT_REJECTED,
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
        WorkflowState.FAILED,
        WorkflowState.CANCELLED,
    ):
        assert ALLOWED_TRANSITIONS[state] == frozenset(), state


def test_only_the_state_machine_ever_assigns_a_workflows_state() -> None:
    writers = []
    for package in ("agents", "api", "database", "engineering", "integrations", "orchestrator",
                    "scripts", "policy_engine", "sandbox", "validation_engine"):  # fmt: skip
        for path in (ROOT / "gtaf_factory" / package).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                targets = node.targets if isinstance(node, ast.Assign) else []
                # (``self.current_state = ...`` on the transition error just reports a state)
                if any(
                    isinstance(t, ast.Attribute)
                    and t.attr == "current_state"
                    and not (isinstance(t.value, ast.Name) and t.value.id == "self")
                    for t in targets
                ):
                    writers.append(path.relative_to(ROOT).as_posix())
    assert sorted(set(writers)) == ["gtaf_factory/orchestrator/state_machine/machine.py"]
