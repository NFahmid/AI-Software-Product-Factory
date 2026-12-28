"""The iteration limit and the human-intervention exit are rules of the state machine itself.

Every test here calls ``WorkflowStateMachine.transition`` directly: that is what the resume
endpoint, the engineering node and any script ends up calling, so what it refuses nobody can get
around.
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.transitions import ALLOWED_TRANSITIONS
from tests.escalation.support import HUMAN, machine, make_resolution, make_workflow
from tests.review.support import ReviewWorld

CR = WorkflowState.CHANGES_REQUIRED
ENG = WorkflowState.ENGINEERING_RUNNING
HIR = WorkflowState.HUMAN_INTERVENTION_REQUIRED


# ----- the transition table ---------------------------------------------------------------------


def test_the_escalation_state_has_exactly_the_documented_edges() -> None:
    assert ALLOWED_TRANSITIONS[HIR] == {CR, WorkflowState.FAILED, WorkflowState.CANCELLED}
    entering = {s for s, targets in ALLOWED_TRANSITIONS.items() if HIR in targets}
    assert entering == {CR, WorkflowState.REVIEW_RUNNING}


def test_the_escalation_state_cannot_jump_anywhere_else(db):
    for target in [
        ENG,
        WorkflowState.CI_RUNNING,
        WorkflowState.REVIEW_RUNNING,
        WorkflowState.REVIEW_PASSED,
    ]:
        workflow = make_workflow(db, HIR)

        with pytest.raises(InvalidWorkflowTransitionError):
            machine(db).transition(db, workflow, target)

        assert workflow.current_state is HIR


# ----- counting: the limit is on engineering runs, counted at the send-back ---------------------


def test_with_a_limit_of_three_runs_one_to_three_start_and_a_fourth_does_not(db):
    for count, allowed in [(0, True), (1, True), (2, True), (3, False), (4, False)]:
        # count = send-backs so far = engineering runs already used up
        workflow = make_workflow(db, CR, iteration_count=count)

        if allowed:
            machine(db).transition(db, workflow, ENG)
            assert workflow.current_state is ENG
        else:
            with pytest.raises(InvalidWorkflowTransitionError, match="iteration_count is "):
                machine(db).transition(db, workflow, ENG)
            assert workflow.current_state is CR


def test_a_refused_fourth_run_is_audited_and_changes_nothing(db: Session) -> None:
    workflow = make_workflow(db, CR, iteration_count=3)

    with pytest.raises(InvalidWorkflowTransitionError):
        machine(db).transition(db, workflow, ENG)

    (event,) = [
        e
        for e in AuditService(db).list_for_workflow(workflow.workflow_id)
        if e.event_type is AuditEventType.LOOP_LIMIT_REACHED
    ]
    meta = event.event_metadata or {}
    assert meta["event"] == "iteration_limit_transition_rejected"
    assert (meta["iteration_count"], meta["allowed_iterations"]) == (3, 3)
    assert workflow.iteration_count == 3


def test_a_send_back_is_counted_by_the_machine_whichever_step_sent_it(db: Session) -> None:
    m = machine(db)
    from_ci = make_workflow(db, WorkflowState.CI_RUNNING)
    from_review = make_workflow(db, WorkflowState.REVIEW_RUNNING)

    m.transition(db, from_ci, CR)
    m.transition(db, from_review, CR)

    assert from_ci.iteration_count == 1 and from_review.iteration_count == 1  # CI path = review


def test_other_transitions_never_touch_the_count(db: Session) -> None:
    workflow = make_workflow(db, CR, iteration_count=2)
    m = machine(db)

    m.transition(db, workflow, ENG)  # a correction run starting
    assert workflow.iteration_count == 2
    m.transition(db, workflow, WorkflowState.CI_RUNNING)
    assert workflow.iteration_count == 2
    m.transition(db, workflow, WorkflowState.FAILED)  # infrastructure failure
    assert workflow.iteration_count == 2


def test_resuming_a_failed_run_neither_advances_nor_resets_the_count(db: Session) -> None:
    workflow = make_workflow(db, CR, iteration_count=2)
    m = machine(db)
    m.transition(db, workflow, ENG)
    m.transition(db, workflow, WorkflowState.FAILED)

    m.restore_from_failed(db, workflow, CR)  # back to the state the run started from
    assert workflow.current_state is CR and workflow.iteration_count == 2

    m.transition(db, workflow, ENG)  # the resumed run uses the same allowance, no more
    assert workflow.iteration_count == 2


def test_the_limit_is_the_machines_argument_and_granted_runs_add_to_it(db: Session) -> None:
    two = make_workflow(db, CR, iteration_count=2)
    with pytest.raises(InvalidWorkflowTransitionError):
        machine(db, max_engineering_iterations=2).transition(db, two, ENG)

    granted = make_workflow(db, CR, iteration_count=3, granted_iterations=1)
    machine(db).transition(db, granted, ENG)  # 3 + 1 granted = 4 runs allowed: the fourth starts
    assert granted.current_state is ENG

    again = make_workflow(db, CR, iteration_count=4, granted_iterations=1)
    with pytest.raises(InvalidWorkflowTransitionError):
        machine(db).transition(db, again, ENG)  # ... and a fifth does not


# ----- entering the escalation state ------------------------------------------------------------


def test_the_limit_escalates_from_changes_required_only_once_it_is_reached(db: Session) -> None:
    early = make_workflow(db, CR, iteration_count=2)
    with pytest.raises(InvalidWorkflowTransitionError, match="nothing to escalate"):
        machine(db).transition(db, early, HIR)

    reached = make_workflow(db, CR, iteration_count=3)
    machine(db).transition(db, reached, HIR)
    assert reached.current_state is HIR


def _review_with_decision(world: ReviewWorld, decision: str | None) -> None:
    if decision is None:
        return
    ArtefactService(world.db).create(
        world.workflow_id,
        ArtefactType.REVIEW_REPORT,
        {
            "decision": decision,
            "source_engineering_run_id": str(world.run.artefact_id),
            "source_engineering_run_version": world.run.version,
        },
        produced_by="reviewer",
    )


@pytest.mark.parametrize("decision", [None, "passed", "changes_required"])
def test_a_review_escalates_only_when_the_reviewer_decided_failed(
    db: Session, decision: str | None
) -> None:
    world = ReviewWorld(db)
    _review_with_decision(world, decision)

    with pytest.raises(InvalidWorkflowTransitionError, match="not 'failed'"):
        machine(db).transition(db, world.workflow, HIR)

    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING


def test_the_reviewers_failed_decision_escalates_at_any_iteration_count(db: Session) -> None:
    world = ReviewWorld(db)
    _review_with_decision(world, "failed")
    assert world.workflow.iteration_count == 0

    machine(db).transition(db, world.workflow, HIR)

    assert world.workflow.current_state is HIR


# ----- leaving it: only with a human's resolution -----------------------------------------------


@pytest.mark.parametrize("target", [CR, WorkflowState.CANCELLED, WorkflowState.FAILED])
def test_nothing_leaves_the_escalation_state_without_a_resolution(
    db: Session, target: WorkflowState
) -> None:
    workflow = make_workflow(db, HIR, iteration_count=3)

    with pytest.raises(InvalidWorkflowTransitionError, match="resolve-intervention"):
        machine(db).transition(db, workflow, target)

    assert workflow.current_state is HIR


@pytest.mark.parametrize(
    ("decision", "target", "granted"),
    [
        (ApprovalDecision.APPROVED, CR, 1),
        (ApprovalDecision.CANCELLED, WorkflowState.CANCELLED, 0),
        (ApprovalDecision.REJECTED, WorkflowState.FAILED, 0),
    ],
)
def test_each_decision_authorises_exactly_its_own_transition(
    db: Session, decision: ApprovalDecision, target: WorkflowState, granted: int
) -> None:
    workflow = make_workflow(db, HIR, iteration_count=3, granted_iterations=granted)
    approval = make_resolution(db, workflow, decision)

    machine(db).transition(db, workflow, target, resolution_approval_id=approval.approval_id)

    assert workflow.current_state is target
    assert workflow.iteration_count == 3  # the grant is not a send-back


def test_a_resolution_for_one_decision_cannot_be_used_for_another(db: Session) -> None:
    workflow = make_workflow(db, HIR, iteration_count=3, granted_iterations=1)
    cancel = make_resolution(db, workflow, ApprovalDecision.CANCELLED)

    with pytest.raises(InvalidWorkflowTransitionError, match="does not authorise"):
        machine(db).transition(db, workflow, CR, resolution_approval_id=cancel.approval_id)


def test_only_a_named_intervention_resolution_of_this_workflow_counts(db: Session) -> None:
    workflow = make_workflow(db, HIR, iteration_count=3)
    other = make_workflow(db, HIR, iteration_count=3)
    cases = {
        "another workflow's": make_resolution(db, other, ApprovalDecision.CANCELLED),
        "a product approval": make_resolution(
            db,
            workflow,
            ApprovalDecision.CANCELLED,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
        ),
        "nobody's": make_resolution(db, workflow, ApprovalDecision.CANCELLED, approved_by="  "),
    }
    for approval in cases.values():
        with pytest.raises(InvalidWorkflowTransitionError):
            machine(db).transition(
                db,
                workflow,
                WorkflowState.CANCELLED,
                resolution_approval_id=approval.approval_id,
            )
    assert workflow.current_state is HIR


def test_a_grant_that_leaves_no_run_is_refused(db: Session) -> None:
    # Defence in depth: even a valid grant approval cannot send a workflow back to
    # CHANGES_REQUIRED if the allowance still does not cover another run.
    workflow = make_workflow(db, HIR, iteration_count=5, granted_iterations=1)  # 4 allowed
    approval = make_resolution(db, workflow, ApprovalDecision.APPROVED, approved_by=HUMAN)

    with pytest.raises(InvalidWorkflowTransitionError, match="no further engineering run"):
        machine(db).transition(db, workflow, CR, resolution_approval_id=approval.approval_id)
