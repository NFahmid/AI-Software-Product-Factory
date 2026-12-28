"""Ctrl+C handling, the live stream view, and the command-line entry point."""

from __future__ import annotations

import io

import pytest
from click import unstyle
from typer.testing import CliRunner

from gtaf_factory.cli import __version__
from gtaf_factory.cli.app import app
from gtaf_factory.cli.format import ASCII_GLYPHS, UNICODE_GLYPHS
from gtaf_factory.cli.interrupts import FORCE_EXIT_CODE, InterruptGuard
from gtaf_factory.cli.ui.stream import StreamView
from gtaf_factory.cli.ui.theme import make_console

# ----- Ctrl+C -----------------------------------------------------------------------------


def guard(answer: bool | BaseException, log: list[str], forced: list[int]) -> InterruptGuard:
    def ask() -> bool:
        log.append("asked")
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return InterruptGuard(
        ask,
        pause=lambda: log.append("pause"),
        resume=lambda: log.append("resume"),
        force_exit=forced.append,
        install=False,
    )


def test_no_carries_on_after_pausing_and_restoring_the_view() -> None:
    log: list[str] = []
    guard(False, log, []).handle()  # returns: the stage continues
    assert log == ["pause", "asked", "resume"]


def test_yes_unwinds_the_stage_with_a_keyboard_interrupt() -> None:
    log: list[str] = []
    with pytest.raises(KeyboardInterrupt):
        guard(True, log, []).handle()
    assert log == ["pause", "asked", "resume"]


def test_a_second_ctrl_c_while_asking_forces_exit() -> None:
    forced: list[int] = []
    g = guard(KeyboardInterrupt(), [], forced)
    g.handle()  # Ctrl+C at the question itself
    assert forced == [FORCE_EXIT_CODE]


def test_a_signal_while_the_question_is_open_forces_exit() -> None:
    forced: list[int] = []
    holder: dict[str, InterruptGuard] = {}

    def ask() -> bool:
        holder["g"].handle()  # a second SIGINT arrives while we are asking
        return False

    holder["g"] = InterruptGuard(ask, force_exit=forced.append, install=False)
    holder["g"].handle()
    assert forced == [FORCE_EXIT_CODE]


def test_the_real_handler_is_installed_and_restored() -> None:
    import signal

    before = signal.getsignal(signal.SIGINT)
    with InterruptGuard(lambda: False) as g:
        assert signal.getsignal(signal.SIGINT) == g.handle
    assert signal.getsignal(signal.SIGINT) == before


# ----- the live view ----------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def view(plain: bool = False, tail: int = 3):  # type: ignore[no-untyped-def]
    out = io.StringIO()
    console = make_console(plain=plain, file=out, width=80)
    clock = Clock()
    return (
        StreamView(
            console,
            ASCII_GLYPHS if plain else UNICODE_GLYPHS,
            plain=plain,
            tail_lines=tail,
            clock=clock,
        ),
        out,
        clock,
        console,
    )


def rendered(v: StreamView, console) -> str:  # type: ignore[no-untyped-def]
    with console.capture() as capture:
        console.print(v.render())
    return capture.get()


def test_the_panel_shows_the_stage_model_attempt_elapsed_time_and_received_text() -> None:
    v, _, clock, console = view()
    v.attempt_started("pm", 1, 3, "deepseek/x")
    assert "waiting for the model" in rendered(v, console)
    v.token('{"opportunity": ')
    v.token('{"title": "A"}')
    clock.now += 12
    shown = rendered(v, console)
    assert "PM Agent" in shown and "deepseek/x" in shown and "Attempt 1/3" in shown
    assert "12s" in shown and "2 chunks" in shown and "30 chars" in shown
    assert '{"opportunity":' in shown


def test_the_panel_says_how_long_it_has_waited_and_how_much_the_model_has_reasoned() -> None:
    v, _, clock, console = view()
    v.attempt_started("design", 1, 3, "deepseek/x")
    clock.now += 45
    assert "waiting for the model" in rendered(v, console)
    assert "45s" in rendered(v, console)
    v.thinking(1200)
    v.thinking(300)
    clock.now += 15
    shown = rendered(v, console)
    assert "thinking" in shown and "1m 00s" in shown and "1,500 chars of reasoning" in shown
    v.token("{")
    assert "writing" in rendered(v, console) and "thinking" not in rendered(v, console)


def test_a_new_attempt_starts_the_wait_and_the_reasoning_afresh() -> None:
    v, _, clock, console = view()
    v.attempt_started("pm", 1, 3, "m")
    v.thinking(500)
    clock.now += 30
    v.attempt_started("pm", 2, 3, "m")
    shown = rendered(v, console)
    assert "waiting for the model" in shown and "reasoning" not in shown


def test_only_the_last_lines_of_the_stream_are_shown() -> None:
    v, _, _, console = view(tail=2)
    v.attempt_started("pm", 1, 3, "m")
    v.token("\n".join(f"line {i}" for i in range(10)))
    shown = rendered(v, console)
    assert "line 9" in shown and "line 8" in shown and "line 5" not in shown


def test_a_retry_starts_a_fresh_answer_and_names_why_the_last_one_failed() -> None:
    v, _, _, console = view()
    v.attempt_started("pm", 1, 3, "m")
    v.token("first answer")
    v.attempt_failed("pm", 1, 3, "story.acceptance_criteria is missing")
    v.attempt_started("pm", 2, 3, "m")
    v.token("second answer")
    shown = rendered(v, console)
    assert "Attempt 1/3: schema validation failed: story.acceptance_criteria is missing" in shown
    assert "second answer" in shown and "first answer" not in shown  # never spliced


def test_plain_mode_prints_lines_and_never_animates() -> None:
    v, out, clock, _ = view(plain=True)
    with v:
        v.attempt_started("design", 1, 3, "m")
        v.token("x" * 50)
        v.attempt_failed("design", 1, 3, "bad")
        clock.now += 5
    text = out.getvalue()
    assert "Design Agent - m: attempt 1/3" in text
    assert "Attempt 1/3: schema validation failed: bad" in text
    assert "received 50 chars in 5s" in text
    assert "\x1b" not in text


# ----- the command line -------------------------------------------------------------------


def test_version_and_help() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0 and result.stdout.strip() == f"factory {__version__}"
    helped = runner.invoke(app, ["--help"])
    assert helped.exit_code == 0
    shown = unstyle(helped.stdout)  # typer forces colour on GitHub Actions
    for word in ("--actor", "--plain", "--debug", "--allow-push", "--local-fixture", "run"):
        assert word in shown


def test_the_two_push_modes_exclude_each_other() -> None:
    result = CliRunner().invoke(app, ["--allow-push", "--local-fixture", "run", "a problem"])
    assert result.exit_code == 2
    assert "exclude each other" in result.output


# ----- pausing the live view --------------------------------------------------------------


def test_resuming_makes_a_new_live_so_lines_printed_meanwhile_are_not_erased() -> None:
    """A restarted ``rich.live.Live`` erases the height of its last frame above the cursor, which
    wiped the questions asked while the view was paused (seen in a real terminal). Resume must
    therefore use a new ``Live``."""
    from gtaf_factory.cli.ui.delivery_view import DeliveryView
    from gtaf_factory.cli.ui.tracker import PipelineTracker

    v, _, _, console = view()
    delivery = DeliveryView(console, UNICODE_GLYPHS, PipelineTracker(UNICODE_GLYPHS), v)
    for target in (v, delivery):
        target.start()
        first = target._live
        assert first is not None
        target.pause()
        assert target._live is None  # off the screen while a question is asked
        target.resume()
        assert target._live is not None and target._live is not first
        target.stop()
        assert target._live is None
        target.resume()  # nothing was paused: no live comes back
        assert target._live is None
