"""The real workflow loop (``WorkflowDriver``) answered by full automation instead of a person.

Same driver, same gates; only ``ctx.gate_decider`` differs. The loop is stopped right after the
gate (``ctx.stop_requested``), so no agent runs.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.automation.authority import AutomationAuthority
from gtaf_factory.automation.decider import AutomationDecider, automatic_decisions
from gtaf_factory.automation.limits import defaults
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine
from tests.automation.conftest import PERSON, attach_task, make_repo, make_workflow


def _automation(db: Session, state: WorkflowState) -> tuple[Workflow, AutomationDecider]:
    conn = make_repo(db)
    session = switch.enable(db, actor=PERSON)
    workflow = make_workflow(db, state, conn)
    attach_task(db, workflow, session.session_id)
    db.commit()
    decider = AutomationDecider(
        authority=AutomationAuthority(session.session_id, PERSON, "svc-test"),
        limits=defaults(),
        task_ref={"id": "cu1"},
    )
    return workflow, decider


def _stop_once_moved(db: Session, workflow_id: Any, start: WorkflowState):  # noqa: ANN202
    def stop() -> bool:
        current = db.get(Workflow, workflow_id)
        return current is not None and current.current_state is not start

    return stop


def test_the_driver_takes_the_product_decision_from_automation_without_a_prompt(
    db: Session, make_ctx, terminal
) -> None:
    workflow, decider = _automation(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    ctx = make_ctx(
        gate_decider=decider,
        stop_requested=_stop_once_moved(
            db, workflow.workflow_id, WorkflowState.AWAITING_PRODUCT_APPROVAL
        ),
    )

    WorkflowDriver(ctx).drive(workflow.workflow_id)

    assert db.get(Workflow, workflow.workflow_id).current_state is WorkflowState.APPROVED_FOR_DESIGN
    [event] = automatic_decisions(db, workflow.workflow_id)
    assert event.event_metadata["gate"] == "product_approval"
    assert "Your decision" not in terminal.output  # nobody was asked


def test_the_driver_takes_the_risky_change_decision_from_automation(db: Session, make_ctx) -> None:
    workflow, decider = _automation(db, WorkflowState.ENGINEERING_RUNNING)
    ArtefactService(db).create(
        workflow.workflow_id,
        ArtefactType.ENGINEERING_RUN,
        {
            "iteration": 1,
            "commit_sha": "c" * 40,
            "branch": "ai-factory/US-001-x",
            "risky_changes": [{"kind": "ci_config", "path": ".gitlab-ci.yml", "detail": "x"}],
        },
        produced_by="engineer",
    )
    WorkflowStateMachine().transition(db, workflow, WorkflowState.AWAITING_CHANGE_APPROVAL)
    db.commit()
    ctx = make_ctx(
        gate_decider=decider,
        stop_requested=_stop_once_moved(
            db, workflow.workflow_id, WorkflowState.AWAITING_CHANGE_APPROVAL
        ),
    )

    WorkflowDriver(ctx).drive(workflow.workflow_id)

    assert db.get(Workflow, workflow.workflow_id).current_state is WorkflowState.CI_RUNNING
    assert ".gitlab-ci.yml" in decider.decisions[0].summary


def test_a_person_at_the_menu_is_still_asked(db: Session, make_ctx, terminal) -> None:
    """Without the automation decider, the same workflow waits for a person (end of input)."""
    workflow, _decider = _automation(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    WorkflowDriver(make_ctx()).drive(workflow.workflow_id)
    assert (
        db.get(Workflow, workflow.workflow_id).current_state
        is WorkflowState.AWAITING_PRODUCT_APPROVAL
    )
    assert automatic_decisions(db, workflow.workflow_id) == []


def test_the_screen_shows_the_switch_and_goes_back_on_enter(
    db: Session, make_ctx, terminal
) -> None:
    from gtaf_factory.cli.screens.automation import automation_screen

    automation_screen(make_ctx("\r"))
    assert "Full automation: OFF" in terminal.output


def test_turning_it_on_lists_what_it_decides_and_records_the_person(
    db: Session, make_ctx, terminal
) -> None:
    from gtaf_factory.cli.screens.automation import _turn_on

    make_repo(db)
    db.commit()  # the CLI's sessions drop what was not committed
    _turn_on(make_ctx("y\r"))
    assert "approve risky change sets" in terminal.output
    session = switch.active_session(db)
    assert session is not None and session.enabled_by == "Test Human"


def test_declining_the_confirmation_changes_nothing(db: Session, make_ctx) -> None:
    from gtaf_factory.cli.screens.automation import _turn_on

    make_repo(db)
    db.commit()  # the CLI's sessions drop what was not committed
    _turn_on(make_ctx("n\r"))
    assert switch.is_on(db) is False
