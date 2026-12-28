"""The start-up header, the main menu and the slash commands."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import COMMANDS, HANDLERS, run_command
from gtaf_factory.cli.control import OpenWorkflow, QuitApp
from gtaf_factory.cli.info import collect_startup_info
from gtaf_factory.cli.screens.main_menu import run_main_menu
from gtaf_factory.cli.ui.header import render_header, waiting_text
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.workflow import WorkflowState
from tests.cli.conftest import ACTOR
from tests.cli.support import ENTER
from tests.cli.test_flows import PROBLEM, create_via_screen, run_new, valid_pm_response

QUIT = "8"  # "Full automation" is 7


def text_of(ctx, renderable) -> str:  # type: ignore[no-untyped-def]
    with ctx.console.capture() as capture:
        ctx.console.print(renderable)
    return capture.get()


def test_the_header_shows_connections_models_target_spend_actor_and_waiting(make_ctx) -> None:
    ctx = make_ctx()
    info = collect_startup_info(ctx)
    shown = text_of(ctx, render_header(info, ctx.glyphs))

    assert "connected" in shown
    assert info.pm_model in shown and info.reviewer_model in shown and info.opencode_model in shown
    assert info.bot_branch_prefix in shown and "dry run" in shown
    assert f"{ACTOR} (test)" in shown
    assert "this month" in shown and "all time" in shown and "months are cut in" in shown
    assert "awaiting product approval" in shown or "nothing waiting" in shown


def test_the_header_says_so_when_the_database_is_down(make_ctx) -> None:
    ctx = make_ctx(db_check=lambda: False)
    info = collect_startup_info(ctx)
    shown = text_of(ctx, render_header(info, ctx.glyphs))
    assert info.usage is None
    assert "not reachable" in shown and "unknown (database not readable)" in shown


def test_the_push_mode_is_shown_from_the_flags(make_ctx) -> None:
    from gtaf_factory.cli.settings import CliOptions

    live = collect_startup_info(make_ctx(options=CliOptions(allow_push=True)))
    local = collect_startup_info(make_ctx(options=CliOptions(local_fixture=True)))
    assert live.push_mode == "live push"
    assert local.push_mode == "local fixture" and local.target_project.startswith("local")


def test_waiting_text_counts_the_three_human_states(make_ctx, db: Session) -> None:
    before = collect_startup_info(make_ctx()).waiting
    workflow = Workflow(name="waiting", created_by="t")
    workflow.current_state = WorkflowState.HUMAN_INTERVENTION_REQUIRED
    db.add(workflow)
    db.flush()
    after_info = collect_startup_info(make_ctx())
    key = WorkflowState.HUMAN_INTERVENTION_REQUIRED
    assert after_info.waiting[key] == before[key] + 1
    assert "human intervention required" in waiting_text(after_info)


def test_every_slash_command_is_listed_and_handled() -> None:
    names = {name for name, _ in COMMANDS}
    assert names == set(HANDLERS)
    assert {
        "/new",
        "/help",
        "/status",
        "/cost",
        "/workflows",
        "/copies",
        "/viewer",
        "/resume",
        "/trace",
        "/changes",
        "/stacks",
        "/failure",
        "/pipeline",
        "/feedback",
        "/audit",
        "/repo",
        "/toggles",
        "/settings",
        "/setup",
        "/pc",
        "/clickup",
        "/demo",
        "/evaluate",
        "/improve",
        "/clear",
        "/quit",
    } <= names


def test_help_status_cost_workflows_and_clear(make_ctx, terminal) -> None:
    ctx = make_ctx()
    for command in ("/help", "/status", "/cost", "/workflows", "/clear"):
        run_command(ctx, command)
    out = terminal.output
    assert "/resume" in out and "AI Software Factory" in out and "this month" in out


def test_unknown_commands_say_so(make_ctx, terminal) -> None:
    run_command(make_ctx(), "/frobnicate")
    assert "Unknown command /frobnicate" in terminal.output


def test_quit_and_resume_are_control_flow(make_ctx, db: Session) -> None:
    ctx = make_ctx()
    with pytest.raises(QuitApp):
        run_command(ctx, "/quit")
    workflow = Workflow(name="x", created_by="t")
    db.add(workflow)
    db.flush()
    with pytest.raises(OpenWorkflow) as opened:
        run_command(ctx, f"/resume {str(workflow.workflow_id)[:8]}")
    assert opened.value.workflow_id == workflow.workflow_id


def test_resume_and_trace_need_a_known_id(make_ctx, terminal) -> None:
    ctx = make_ctx()
    run_command(ctx, "/resume")
    run_command(ctx, "/trace zzzz")
    assert "Usage: /resume <id>" in terminal.output
    assert "No single workflow matches 'zzzz'" in terminal.output


def test_the_menu_quits_and_runs_commands_typed_at_it(make_ctx, terminal) -> None:
    ctx = make_ctx("/", "/help", ENTER, QUIT)
    run_main_menu(ctx, show_header=False)
    assert "list the commands" in terminal.output and "Goodbye" in terminal.output


def test_the_menu_starts_a_workflow_and_the_resume_command_continues_one(
    make_ctx, llm, db: Session, terminal
) -> None:
    ctx = create_via_screen(make_ctx, llm, "7", responses=[valid_pm_response()])
    run_new(ctx)
    workflow = db.query(Workflow).order_by(Workflow.created_at.desc()).first()
    assert workflow is not None
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL

    # /resume -> the gate -> decide later -> "What next?" -> Enter (home) -> quit
    again = make_ctx("/", f"/resume {str(workflow.workflow_id)[:8]}", ENTER, "7", ENTER, QUIT)
    run_main_menu(again, show_header=False)
    assert terminal.output.count("Product decision") >= 2  # shown again on resume
    assert PROBLEM[:20] in terminal.output


def test_the_cost_and_details_screens_work_from_the_menu(make_ctx, llm, db, terminal) -> None:
    ctx = create_via_screen(make_ctx, llm, "7", responses=[valid_pm_response()])
    run_new(ctx)
    # System ("6") -> Cost ("3") -> Back -> Back; Workflows ("2") -> newest ("1") -> Trace ("2")
    # -> Back -> Cost breakdown ("3") -> Back -> Main menu ("9") -> quit
    menu = make_ctx("6", "3", ENTER, ENTER, "2", "1", "2", ENTER, "3", ENTER, "9", QUIT)
    run_main_menu(menu, show_header=False)
    assert "Cost by stage and iteration" in terminal.output
    assert "User Story" in terminal.output  # the traceability chain
