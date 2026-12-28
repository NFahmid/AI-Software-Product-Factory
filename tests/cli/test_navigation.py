"""Moving between screens: each opens clean, stays until you go back, and home is redrawn clean.

``ctx.screens_cleared`` counts the clears, so the tests can see where one screen ends and the next
begins without a terminal. The real clear is checked separately on a console that is a terminal.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.control import OpenWorkflow
from gtaf_factory.cli.gates import GateOutcome, product_gate
from gtaf_factory.cli.screens.cost import cost_screen
from gtaf_factory.cli.screens.details import details_screen
from gtaf_factory.cli.screens.main_menu import run_main_menu
from gtaf_factory.cli.ui.prompts import PlainPrompter
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from tests.cli.support import CTRL_C, ENTER, NO_FILES
from tests.cli.test_changes import run_with_changes
from tests.cli.test_flows import APPROVE, LATER, create_via_screen, run_new, valid_pm_response

QUIT = "8"  # "Full automation" is 7


# ----- the clear itself -------------------------------------------------------------------


def test_clear_screen_clears_a_real_terminal_but_not_plain_output_or_a_pipe(
    make_ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    buffer = io.StringIO()
    terminal = Console(file=buffer, force_terminal=True, width=80)
    ctx = make_ctx(console=terminal)
    ctx.clear_screen()
    assert "\x1b[2J" in buffer.getvalue()  # the terminal was cleared

    piped = make_ctx()  # the buffer console is not a terminal: Rich writes nothing for a clear
    piped.clear_screen()
    assert piped.screens_cleared == 1

    from gtaf_factory.cli.settings import CliOptions

    out = io.StringIO()
    plain = make_ctx(
        console=Console(file=out, force_terminal=True, width=80), options=CliOptions(plain=True)
    )
    plain.clear_screen()
    assert "\x1b[2J" not in out.getvalue()  # --plain never clears, even on a terminal


def test_a_screen_starts_clean_with_a_breadcrumb(make_ctx, terminal) -> None:
    ctx = make_ctx()
    begin_screen(ctx, "Cost report")
    assert ctx.screens_cleared == 1
    assert "Home › Cost report" in terminal.output


# ----- home and the screens off it --------------------------------------------------------


def test_home_is_drawn_clean_and_a_screen_stays_until_you_go_back(make_ctx, terminal) -> None:
    # System ("6") -> Cost report ("3") -> Back -> Back -> Quit
    ctx = make_ctx("6", "3", ENTER, ENTER, QUIT)
    run_main_menu(ctx)
    # home, system, cost, system, home
    assert ctx.screens_cleared == 5
    assert "Home › Cost report" in terminal.output and "this month" in terminal.output


def test_a_screen_does_not_return_by_itself(make_ctx) -> None:
    """Without a "back" the cost screen is still waiting: the keyboard closes while it waits."""
    ctx = make_ctx("4")
    with pytest.raises(EOFError):
        cost_screen(ctx)
    cost_screen(make_ctx(ENTER))  # and Enter (or Ctrl+C) leaves it
    cost_screen(make_ctx(CTRL_C))


def test_a_printing_command_leaves_its_output_but_a_screen_command_redraws_home(
    make_ctx, terminal
) -> None:
    ctx = make_ctx("/", "/help", ENTER, QUIT)
    run_main_menu(ctx)
    assert ctx.screens_cleared == 1  # only the first home: /help printed below the menu
    assert "list the commands" in terminal.output

    again = make_ctx("/", "/clear", ENTER, QUIT)
    run_main_menu(again)
    assert again.screens_cleared == 3  # home, the clear itself, home redrawn after it


def test_settings_redraws_itself_to_show_the_new_state_and_stays_until_back(
    make_ctx, terminal
) -> None:
    ctx = make_ctx("5", "1", "y", ENTER, ENTER, QUIT)  # Settings -> turn push on -> Back -> Quit
    run_main_menu(ctx)
    assert ctx.options.allow_push is True
    # home, settings, settings again (redrawn with the change), home
    assert ctx.screens_cleared == 4
    assert terminal.output.count("Push mode") == 2 and "live push" in terminal.output


# ----- a workflow's screen ----------------------------------------------------------------


def test_a_workflow_stays_on_its_screen_and_goes_back_to_the_list_or_home(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)

    ctx = make_ctx(ENTER)  # Enter = the default, back to the list
    assert details_screen(ctx, loop.workflow_id) == "list"
    assert ctx.screens_cleared == 1
    assert "Home › Workflow" in terminal.output

    # Down moves from default ("list") to the final option ("home")
    from tests.cli.support import DOWN

    assert details_screen(make_ctx(DOWN, ENTER), loop.workflow_id) == "home"
    assert details_screen(make_ctx(CTRL_C), loop.workflow_id) == "list"


def test_the_workflow_list_to_a_workflow_and_back_to_the_list_then_home(
    make_ctx, llm, db: Session
) -> None:
    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    run_new(ctx)

    # Workflows ("2") -> newest workflow ("1") -> Enter (Back to list) -> Enter (Back to home) -> Quit
    nav = make_ctx("2", "1", ENTER, ENTER, QUIT)
    run_main_menu(nav)
    # home, workflows, details, workflows, home
    assert nav.screens_cleared == 5


def test_a_main_menu_choice_from_a_workflow_redraws_home_clean(make_ctx, llm, db: Session) -> None:
    from tests.cli.support import DOWN

    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    run_new(ctx)
    # Workflows ("2") -> workflow ("1") -> Down+Enter ("Main menu") -> Quit
    nav = make_ctx("2", "1", DOWN, ENTER, QUIT)
    run_main_menu(nav)
    assert nav.screens_cleared == 4  # home, workflows, details, home


def test_continue_this_workflow_starts_it_from_where_it_stopped(make_ctx, llm, db: Session) -> None:
    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    workflow_id = run_new(ctx)
    with pytest.raises(OpenWorkflow) as opened:
        details_screen(make_ctx("1"), workflow_id)  # "Continue this workflow"
    assert opened.value.workflow_id == workflow_id


def test_plain_output_has_no_menu_to_wait_on(make_ctx, tmp_path: Path, db: Session) -> None:
    loop = run_with_changes(tmp_path, db)
    out = io.StringIO()
    ctx = make_ctx(prompter=PlainPrompter(io.StringIO(""), out))  # nothing could be read
    assert details_screen(ctx, loop.workflow_id) == "list"
    wait_back(ctx)  # returns at once, no question asked


# ----- after a workflow's run -------------------------------------------------------------


def test_a_finished_run_stays_on_screen_until_you_choose_what_next(
    make_ctx, llm, db: Session
) -> None:
    llm.responses.append(valid_pm_response())
    # New workflow -> review & run options -> the gate -> decide later -> "What next?" -> Enter (home) -> Quit
    statement = "A problem to solve in one sentence."
    ctx = make_ctx("1", statement, "\x1b\r", ENTER, NO_FILES, ENTER, LATER, ENTER, QUIT)
    run_main_menu(ctx)
    # home, new workflow, review & run options, the workflow's run, the gate, home (after "What next?")
    assert ctx.screens_cleared == 6


# ----- inside a decision ------------------------------------------------------------------


def test_the_gate_redraws_after_a_view_but_not_after_a_command(make_ctx, llm, db: Session) -> None:
    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    workflow_id = run_new(ctx)

    viewed = make_ctx("5", LATER)  # raw JSON, then decide later
    assert product_gate(viewed, workflow_id) is GateOutcome.LATER
    assert viewed.screens_cleared == 2  # the card, then the card again with the JSON under it

    commanded = make_ctx("/", "/help", ENTER, LATER)
    assert product_gate(commanded, workflow_id) is GateOutcome.LATER
    assert commanded.screens_cleared == 1  # the command's output stays above the menu


def test_the_gate_keeps_a_refusal_on_screen(make_ctx, llm, db: Session, terminal) -> None:
    """A message the person has to read is not cleared by the redraw that follows it."""
    ctx = create_via_screen(make_ctx, llm, LATER, responses=[valid_pm_response()])
    workflow_id = run_new(ctx)
    before = terminal.output.count("Product decision")
    # Approve with a comment, then decide later is never reached: approve records and returns.
    approving = make_ctx(APPROVE, ENTER)
    assert product_gate(approving, workflow_id) is GateOutcome.APPROVED
    assert approving.screens_cleared == 1
    assert terminal.output.count("Product decision") == before + 1


def test_a_gate_command_runs_through_run_command_without_clearing(make_ctx) -> None:
    ctx = make_ctx()
    run_command(ctx, "/help")
    assert ctx.screens_cleared == 0
