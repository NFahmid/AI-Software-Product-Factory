"""The real prompt_toolkit prompter, driven by piped keystrokes."""

from __future__ import annotations

import pytest

from gtaf_factory.cli.ui.prompts import Option, parse_yes_no
from tests.cli.support import CTRL_C, CTRL_D, DOWN, ENTER, ESC_ENTER, UP, scripted

OPTIONS = [
    Option("new", "Start a new workflow"),
    Option("resume", "Resume"),
    Option("quit", "Quit"),
]


def test_enter_selects_the_highlighted_option() -> None:
    with scripted(ENTER) as (prompter, _):
        assert prompter.select("Menu", OPTIONS) == "new"


def test_arrow_keys_move_the_highlight_and_wrap() -> None:
    with scripted(DOWN, DOWN, ENTER) as (prompter, _):
        assert prompter.select("Menu", OPTIONS) == "quit"
    with scripted(UP, ENTER) as (prompter, _):
        assert prompter.select("Menu", OPTIONS) == "quit"  # up from the first wraps to the last


def test_a_number_key_selects_at_once() -> None:
    with scripted("2") as (prompter, _):
        assert prompter.select("Menu", OPTIONS) == "resume"


def test_slash_opens_a_command_line_and_returns_the_command() -> None:
    with scripted("/", "/status", ENTER) as (prompter, _):
        assert prompter.select("Menu", OPTIONS) == "/status"


def test_an_empty_command_line_returns_to_the_menu() -> None:
    with scripted("/", ENTER, "3") as (prompter, _):
        assert prompter.select("Menu", OPTIONS) == "quit"


def test_ctrl_c_and_end_of_input_are_raised_never_answered() -> None:
    with scripted(CTRL_C) as (prompter, _):
        with pytest.raises(KeyboardInterrupt):
            prompter.select("Menu", OPTIONS)
    with scripted(CTRL_D) as (prompter, _):
        with pytest.raises(EOFError):
            prompter.select("Menu", OPTIONS)


def test_text_returns_what_was_typed() -> None:
    with scripted("hello there", ENTER) as (prompter, _):
        assert prompter.text("Say") == "hello there"


def test_multiline_keeps_newlines_and_submits_on_esc_enter() -> None:
    with scripted("line one", ENTER, "line two", ESC_ENTER) as (prompter, _):
        assert prompter.multiline("Problem") == "line one\nline two"


def test_confirm_needs_an_explicit_yes() -> None:
    with scripted("y", ENTER) as (prompter, _):
        assert prompter.confirm("Sure?") is True
    with scripted(ENTER) as (prompter, _):
        assert prompter.confirm("Sure?") is False  # the default is no
    with scripted("maybe", ENTER, "n", ENTER) as (prompter, _):
        assert prompter.confirm("Sure?") is False  # an unclear answer is asked again


def test_confirm_does_not_turn_end_of_input_into_an_answer() -> None:
    with scripted(CTRL_D) as (prompter, _):
        with pytest.raises(EOFError):
            prompter.confirm("Sure?")


def test_parse_yes_no() -> None:
    assert parse_yes_no("YES", False) is True
    assert parse_yes_no(" n ", True) is False
    assert parse_yes_no("", True) is True
    assert parse_yes_no("what", True) is None


MANY = [Option(f"o{i}", f"Option {i}") for i in range(1, 38)]  # 37 rows


def test_every_row_of_a_long_list_is_numbered() -> None:
    import io

    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.plain_text import PlainTextOutput

    from gtaf_factory.cli.ui.prompts import PromptToolkitPrompter
    from tests.cli.support import COMMANDS

    screen = io.StringIO()
    with create_pipe_input() as pipe:
        pipe.send_text(ENTER)
        prompter = PromptToolkitPrompter(COMMANDS, input=pipe, output=PlainTextOutput(screen))
        prompter.select("Menu", MANY, long_numbers=True)
    text = " ".join(screen.getvalue().split())
    assert "37 Option 37" in text and "12 Option 12" in text


def test_two_digits_choose_a_row_past_nine() -> None:
    with scripted("3", "7") as (prompter, _):
        assert prompter.select("Menu", MANY, long_numbers=True) == "o37"
    with scripted("5") as (prompter, _):  # no row 50 or above: chosen at once
        assert prompter.select("Menu", MANY, long_numbers=True) == "o5"


def test_a_digit_that_could_start_a_longer_number_waits_for_enter() -> None:
    with scripted("3", ENTER) as (prompter, _):
        assert prompter.select("Menu", MANY, long_numbers=True) == "o3"
    with scripted("3", DOWN, ENTER) as (prompter, _):  # an arrow drops the half-typed number
        assert prompter.select("Menu", MANY, long_numbers=True) == "o4"


def test_without_long_numbers_a_digit_still_picks_at_once_in_a_long_menu() -> None:
    with scripted("1") as (prompter, _):
        assert prompter.select("Menu", MANY) == "o1"
