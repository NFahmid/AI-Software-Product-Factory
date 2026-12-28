"""Full automation answers each question by rule and writes each answer down."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.automation.decider import automatic_decisions
from gtaf_factory.automation.limits import defaults
from gtaf_factory.cli.gates import EscalationOutcome, GateOutcome
from gtaf_factory.database.models.approval import Approval, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.engineer.resume import ResumeBudget
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine
from gtaf_factory.policy_engine import PolicyEngine
from tests.automation.conftest import (
    PERSON,
    attach_task,
    make_ctx,
    make_decider,
    make_repo,
    make_workflow,
)


def _approvals(db: Session, workflow_id: Any, kind: ApprovalType) -> list[Approval]:
    return list(
        db.query(Approval).filter(
            Approval.workflow_id == workflow_id, Approval.approval_type == kind
        )
    )


def test_stories_are_approved_on_behalf_of_the_person_and_audited(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    decider = make_decider(automation_on.session.session_id, task_ref={"id": "cu1"})

    assert decider.product(make_ctx(db, policy), wf.workflow_id) is GateOutcome.APPROVED

    assert wf.current_state is WorkflowState.APPROVED_FOR_DESIGN
    [approval] = _approvals(db, wf.workflow_id, ApprovalType.PRODUCT_APPROVAL)
    assert approval.approved_by == f"automation:test-runner for {PERSON}"
    human = (
        db.query(AuditEvent)
        .filter(
            AuditEvent.workflow_id == wf.workflow_id,
            AuditEvent.event_type == AuditEventType.HUMAN_APPROVAL,
        )
        .one()
    )
    assert human.actor_type is AuditActorType.SYSTEM  # never passed off as a person's own click
    [event] = automatic_decisions(db, wf.workflow_id)
    meta = event.event_metadata
    assert meta["gate"] == "product_approval" and meta["decision"] == "approved"
    assert meta["on_behalf_of"] == PERSON
    assert meta["automation_session_id"] == str(automation_on.session.session_id)
    assert meta["clickup_task"] == {"id": "cu1"}


def test_a_workflow_started_by_hand_is_never_decided_automatically(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL, automation_on.conn)
    decider = make_decider(automation_on.session.session_id)

    assert decider.product(make_ctx(db, policy), wf.workflow_id) is GateOutcome.LATER
    assert wf.current_state is WorkflowState.AWAITING_PRODUCT_APPROVAL
    assert _approvals(db, wf.workflow_id, ApprovalType.PRODUCT_APPROVAL) == []
    assert "not taken from the backlog" in (decider.stop_reason or "")


def test_nothing_is_decided_once_automation_is_turned_off(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    switch.disable(db, actor=PERSON)
    decider = make_decider(automation_on.session.session_id)
    assert decider.product(make_ctx(db, policy), wf.workflow_id) is GateOutcome.LATER
    assert wf.current_state is WorkflowState.AWAITING_PRODUCT_APPROVAL


def _risky_workflow(db: Session, conn: Any) -> Any:
    wf = make_workflow(db, WorkflowState.ENGINEERING_RUNNING, conn)
    ArtefactService(db).create(
        wf.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        {
            "iteration": 1,
            "commit_sha": "b" * 40,
            "branch": "ai-factory/US-001-x",
            "risky_changes": [{"kind": "install_script", "path": "package.json", "detail": "x"}],
        },
        produced_by="engineer",
    )
    WorkflowStateMachine().transition(db, wf, WorkflowState.AWAITING_CHANGE_APPROVAL)
    db.flush()
    return wf


def test_a_risky_change_set_is_approved_with_its_items_as_evidence(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = _risky_workflow(db, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    decider = make_decider(automation_on.session.session_id)

    assert decider.change_set(make_ctx(db, policy), wf.workflow_id) is GateOutcome.APPROVED

    assert wf.current_state is WorkflowState.CI_RUNNING
    [event] = automatic_decisions(db, wf.workflow_id)
    assert event.event_metadata["gate"] == "risky_change_set"
    assert event.event_metadata["evidence"]["risky_items"][0]["path"] == "package.json"
    assert "package.json" in decider.decisions[0].summary


def test_a_risky_change_set_of_a_manual_workflow_still_needs_a_person(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = _risky_workflow(db, automation_on.conn)
    decider = make_decider(automation_on.session.session_id)
    assert decider.change_set(make_ctx(db, policy), wf.workflow_id) is GateOutcome.LATER
    assert wf.current_state is WorkflowState.AWAITING_CHANGE_APPROVAL


def test_an_escalation_gets_one_grant_and_then_ends_as_failed(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(
        db, WorkflowState.HUMAN_INTERVENTION_REQUIRED, automation_on.conn, iteration_count=5
    )
    attach_task(db, wf, automation_on.session.session_id)
    decider = make_decider(automation_on.session.session_id)
    ctx = make_ctx(db, policy)

    assert decider.escalation(ctx, wf.workflow_id) is EscalationOutcome.GRANTED
    assert wf.current_state is WorkflowState.CHANGES_REQUIRED
    assert wf.granted_iterations == 2

    wf.current_state = WorkflowState.HUMAN_INTERVENTION_REQUIRED  # the extra runs failed too
    db.flush()
    assert decider.escalation(ctx, wf.workflow_id) is EscalationOutcome.MARKED_FAILED
    assert wf.current_state is WorkflowState.FAILED
    gates = [
        (e.event_metadata["gate"], e.event_metadata["decision"])
        for e in automatic_decisions(db, wf.workflow_id)
    ]
    assert gates == [("escalation", "declined"), ("escalation", "approved")]


def test_no_extra_runs_when_the_limit_is_zero(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.HUMAN_INTERVENTION_REQUIRED, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    decider = make_decider(
        automation_on.session.session_id, limits=replace(defaults(), max_extra_iterations=0)
    )
    assert (
        decider.escalation(make_ctx(db, policy), wf.workflow_id) is EscalationOutcome.MARKED_FAILED
    )


def test_push_is_refused_in_a_dry_run_and_for_a_repository_not_enabled(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.READY_FOR_IMPLEMENTATION, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    ctx = make_ctx(db, policy)
    dry = make_decider(automation_on.session.session_id, dry_run=True)
    assert dry.confirm_push(ctx, wf.workflow_id, "Push?") is False
    assert "dry run" in (dry.stop_reason or "")

    live = make_decider(automation_on.session.session_id)
    assert live.confirm_push(ctx, wf.workflow_id, "Push?") is True

    other = make_repo(db, enabled=False)
    wf2 = make_workflow(db, WorkflowState.READY_FOR_IMPLEMENTATION, other)
    attach_task(db, wf2, automation_on.session.session_id)
    assert live.confirm_push(ctx, wf2.workflow_id, "Push?") is False


def test_the_resume_budget_is_a_ceiling_not_a_question(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.FAILED, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    decider = make_decider(automation_on.session.session_id)
    budget = ResumeBudget(iteration=1, resumed=10, policy_limit=10, granted=0, hard_cap=10)
    assert decider.resume_limit(make_ctx(db, policy), wf.workflow_id, budget) is None
    assert "resumes" in (decider.stop_reason or "")


def test_a_temporary_pause_is_left_for_the_service_to_retry(
    db: Session, policy: PolicyEngine, automation_on: Any
) -> None:
    wf = make_workflow(db, WorkflowState.REVIEW_RUNNING, automation_on.conn)
    attach_task(db, wf, automation_on.session.session_id)
    decider = make_decider(automation_on.session.session_id)
    assert decider.retry_after_pause(make_ctx(db, policy), wf.workflow_id, "Review") is False
    assert decider.paused is True


def test_the_mr_description_lists_the_automatic_decisions_only_when_there_are_some() -> None:
    from gtaf_factory.orchestrator.merge_request.description import (
        MrDescriptionData,
        build_mr_description,
    )

    plain_run = build_mr_description(MrDescriptionData(story_id="US-1", story_title="Dark mode"))
    assert "Decided automatically" not in plain_run
    automated = build_mr_description(
        MrDescriptionData(
            story_id="US-1",
            story_title="Dark mode",
            automation_on_behalf_of=PERSON,
            automatic_decisions=["risky_change_set: approved, package.json"],
        )
    )
    assert "Decided automatically by the factory" in automated
    assert PERSON in automated and "package.json" in automated
