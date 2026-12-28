"""The "Delete a workflow" screen: it shows what goes and what stays, and deletes only on the id.

Real prompter on scripted keys, real screens and a real database (one rolled-back transaction per
test). The workflows are made by the test and flushed with ``commit`` so they survive the rollback
the fake session does when a screen closes it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from gtaf_factory.cli.screens.delete_workflow import confirm_and_delete, delete_workflow_screen
from gtaf_factory.cli.screens.main_menu import main_options
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from tests.cli.support import CTRL_C, ENTER
from tests.test_workflow_deletion import make_workflow, running_evaluation


def stored(db: Session, *args: object, **kwargs: object) -> Workflow:
    workflow = make_workflow(db, *args, **kwargs)  # type: ignore[arg-type]
    db.commit()
    return workflow


def exists(db: Session, workflow: Workflow) -> bool:
    db.expire_all()
    return db.get(Workflow, workflow.workflow_id) is not None


def flat(text: str) -> str:
    """The printed text with line breaks and runs of spaces collapsed (long lines wrap)."""
    return " ".join(text.split())


def short(workflow: Workflow) -> str:
    return str(workflow.workflow_id)[:8]


def test_the_menu_reaches_delete_via_workflows_hub(make_ctx) -> None:
    keys = [o.key for o in main_options(make_ctx())]

    assert keys == [
        "new",
        "workflows",
        "workspace",
        "quality",
        "settings",
        "system",
        "automation",
        "quit",
    ]


def test_the_confirmation_shows_what_goes_and_what_stays(make_ctx, db, terminal) -> None:
    workflow = stored(db, "Show me what goes", with_mr=True)

    deleted = confirm_and_delete(make_ctx(ENTER), workflow.workflow_id)  # Enter: cancel

    assert deleted is False and exists(db, workflow)
    out = terminal.output
    for expected in (
        f"Delete workflow {short(workflow)}?",
        "Show me what goes",
        "This is deleted for good",
        "runs of its agents",
        "audit trail entries",
        "$0.0125",
        "This stays",
        "ai-factory/US-001-demo",
        "Draft merge request !62",
        "Repository profiles",
        "There is no undo",
    ):
        assert expected in out, expected


def test_typing_the_id_deletes_the_workflow_and_says_what_was_removed(
    make_ctx, db, terminal
) -> None:
    workflow = stored(db)

    deleted = confirm_and_delete(make_ctx(short(workflow), ENTER), workflow.workflow_id)

    assert deleted is True and not exists(db, workflow)
    assert f"Deleted workflow {short(workflow)}" in terminal.output
    assert "still in GitLab" in flat(terminal.output)


def test_the_id_is_matched_without_regard_to_case_or_spaces(make_ctx, db) -> None:
    workflow = stored(db)

    deleted = confirm_and_delete(
        make_ctx(f"  {short(workflow).upper()}  ", ENTER), workflow.workflow_id
    )

    assert deleted is True and not exists(db, workflow)


def test_a_wrong_id_deletes_nothing_and_says_so(make_ctx, db, terminal) -> None:
    workflow = stored(db)

    deleted = confirm_and_delete(make_ctx("not-the-id", ENTER), workflow.workflow_id)

    assert deleted is False and exists(db, workflow)
    assert "not the id, so nothing was deleted" in terminal.output


def test_enter_alone_cancels(make_ctx, db, terminal) -> None:
    workflow = stored(db)

    deleted = confirm_and_delete(make_ctx(ENTER), workflow.workflow_id)

    assert deleted is False and exists(db, workflow)
    assert "Not deleted." in terminal.output


def test_ctrl_c_at_the_question_cancels(make_ctx, db, terminal) -> None:
    workflow = stored(db)

    deleted = confirm_and_delete(make_ctx(CTRL_C), workflow.workflow_id)

    assert deleted is False and exists(db, workflow)
    assert "Not deleted." in terminal.output


def test_a_workflow_that_may_still_be_running_asks_whether_it_is_really_dead(
    make_ctx, db, terminal
) -> None:
    workflow = stored(db, state=WorkflowState.ENGINEERING_RUNNING)

    declined = confirm_and_delete(make_ctx("n", ENTER), workflow.workflow_id)

    assert declined is False and exists(db, workflow)
    # The question itself is drawn by the prompt, not the console; the warning above it is printed.
    assert "still open" in flat(terminal.output)

    confirmed = confirm_and_delete(
        make_ctx("y", ENTER, short(workflow), ENTER), workflow.workflow_id
    )

    assert confirmed is True and not exists(db, workflow)


def test_a_workflow_being_evaluated_warns_and_asks_before_deleting(make_ctx, db, terminal) -> None:
    workflow = stored(db)
    running_evaluation(db, workflow, timedelta(seconds=1))
    db.commit()

    declined = confirm_and_delete(make_ctx("n", ENTER), workflow.workflow_id)

    assert declined is False and exists(db, workflow)
    assert "evaluation is running now" in flat(terminal.output)

    confirmed = confirm_and_delete(
        make_ctx("y", ENTER, short(workflow), ENTER), workflow.workflow_id
    )

    assert confirmed is True and not exists(db, workflow)


def test_ctrl_c_at_the_evaluation_question_keeps_the_workflow(make_ctx, db) -> None:
    workflow = stored(db)
    running_evaluation(db, workflow, timedelta(seconds=1))
    db.commit()

    assert confirm_and_delete(make_ctx(CTRL_C), workflow.workflow_id) is False
    assert exists(db, workflow)


def test_a_missing_workflow_is_reported_not_crashed(make_ctx, db, terminal) -> None:
    workflow = stored(db)
    confirm_and_delete(make_ctx(short(workflow), ENTER), workflow.workflow_id)

    again = confirm_and_delete(make_ctx(ENTER), workflow.workflow_id)

    assert again is False and "no longer exists" in terminal.output


def test_the_screen_lists_workflows_deletes_the_chosen_one_and_goes_back(
    make_ctx, db, terminal
) -> None:
    workflow = stored(db, "Listed first", state=WorkflowState.CANCELLED)
    workflow.updated_at = datetime.now(UTC) + timedelta(days=1)  # newest, so it is listed first
    db.commit()

    # 1 = the first listed; type its id; Enter leaves the result screen; Ctrl+C leaves the list.
    ctx = make_ctx("1", short(workflow), ENTER, ENTER, CTRL_C)
    delete_workflow_screen(ctx)

    assert not exists(db, workflow)
    assert "Home › Delete a workflow" in terminal.output
    assert f"Deleted workflow {short(workflow)}" in terminal.output
