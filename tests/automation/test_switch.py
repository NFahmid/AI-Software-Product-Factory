"""The full-automation switch and the authority every automatic decision needs."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.automation.authority import AutomationAuthority, AutomationNotAllowedError, verify
from gtaf_factory.automation.limits import resolve
from gtaf_factory.database.models.workflow import WorkflowState
from tests.automation.conftest import PERSON, RUNNER, attach_task, make_repo, make_workflow


def test_it_is_off_until_a_person_turns_it_on(db: Session) -> None:
    assert switch.is_on(db) is False
    make_repo(db)
    session = switch.enable(db, actor=PERSON)
    assert switch.is_on(db) is True
    assert switch.active_session(db).session_id == session.session_id
    assert session.enabled_by == PERSON
    assert session.limits_snapshot["max_cost_per_task_usd"] > 0


@pytest.mark.parametrize("actor", ["", "automation", "system:scheduler", "deploy-bot"])
def test_only_a_person_can_turn_it_on(db: Session, actor: str) -> None:
    make_repo(db)
    with pytest.raises(switch.AutomationSwitchError):
        switch.enable(db, actor=actor)
    assert switch.is_on(db) is False


def test_it_refuses_without_a_repository_that_has_a_backlog(db: Session) -> None:
    make_repo(db, backlog=None)
    make_repo(db, enabled=False)
    with pytest.raises(switch.AutomationSwitchError, match="No repository is ready"):
        switch.enable(db, actor=PERSON)


def test_turning_it_off_closes_the_session_with_who_and_why(db: Session) -> None:
    make_repo(db)
    session = switch.enable(db, actor=PERSON)
    assert switch.disable(db, actor="Sam Ops", reason="maintenance") is True
    assert switch.is_on(db) is False
    assert session.disabled_by == "Sam Ops" and session.disabled_reason == "maintenance"
    assert switch.disable(db, actor="Sam Ops") is False


def test_limits_are_changed_by_a_person_within_their_range(db: Session) -> None:
    limits = switch.set_limit(db, actor=PERSON, name="daily_budget_usd", value="12.5")
    assert limits.daily_budget_usd == 12.5
    assert switch.current_limits(db).daily_budget_usd == 12.5
    with pytest.raises(ValueError):
        switch.set_limit(db, actor=PERSON, name="max_extra_iterations", value=99)
    with pytest.raises(switch.AutomationSwitchError):
        switch.set_limit(db, actor="automation", name="daily_budget_usd", value=1)
    # a bad stored value is ignored, not trusted
    assert resolve({"daily_budget_usd": "lots"}).daily_budget_usd == resolve({}).daily_budget_usd


def test_the_authority_holds_only_for_its_own_session_and_workflows(db: Session) -> None:
    conn = make_repo(db)
    session = switch.enable(db, actor=PERSON)
    authority = AutomationAuthority(session.session_id, PERSON, RUNNER)

    manual = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL, conn)
    with pytest.raises(AutomationNotAllowedError, match="not taken from the backlog"):
        verify(db, authority, manual.workflow_id)

    automated = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL, conn)
    attach_task(db, automated, session.session_id)
    verify(db, authority, automated.workflow_id)

    with pytest.raises(AutomationNotAllowedError):
        verify(
            db,
            AutomationAuthority(session.session_id, "someone else", RUNNER),
            automated.workflow_id,
        )

    switch.disable(db, actor=PERSON)
    with pytest.raises(AutomationNotAllowedError, match="off"):
        verify(db, authority, automated.workflow_id)
