"""``reported_step``: one step reported to an observer that can never change the outcome."""

from __future__ import annotations

import pytest

from gtaf_factory.factory_common.progress import ProgressSink, reported_step


class Log(ProgressSink):
    def __init__(self) -> None:
        self.events: list[tuple[object, ...]] = []

    def step_started(self, stage: str, text: str) -> None:
        self.events.append(("started", stage, text))

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        self.events.append(("finished", stage, result, ok))


def test_a_step_is_reported_when_it_starts_and_with_its_result_when_it_ends() -> None:
    log = Log()

    with reported_step(log, "pm", "Cloning demo/app") as step:
        step.result = "commit abc12345"

    assert log.events == [
        ("started", "pm", "Cloning demo/app"),
        ("finished", "pm", "commit abc12345", True),
    ]


def test_a_step_with_nothing_to_say_ends_without_a_result() -> None:
    log = Log()

    with reported_step(log, "pm", "Saving"):
        pass

    assert log.events[-1] == ("finished", "pm", None, True)


def test_a_failure_is_reported_with_its_first_line_and_still_raises() -> None:
    log = Log()

    with pytest.raises(ValueError, match="boom"):
        with reported_step(log, "pm", "Cloning"):
            raise ValueError("boom\nsecond line")

    assert log.events[-1] == ("finished", "pm", "boom", False)


def test_what_the_step_said_before_failing_wins_over_the_exception_text() -> None:
    log = Log()

    with pytest.raises(RuntimeError):
        with reported_step(log, "pm", "Checking the stack") as step:
            step.result = "not supported yet: ruby"
            raise RuntimeError("an internal detail")

    assert log.events[-1] == ("finished", "pm", "not supported yet: ruby", False)


def test_an_exception_without_a_message_is_named_by_its_type() -> None:
    log = Log()

    with pytest.raises(KeyError):
        with reported_step(log, "pm", "Looking"):
            raise KeyError

    assert log.events[-1][2] == "KeyError" and log.events[-1][3] is False


def test_an_interrupt_is_reported_as_interrupted_and_propagates() -> None:
    log = Log()

    with pytest.raises(KeyboardInterrupt):
        with reported_step(log, "pm", "Waiting"):
            raise KeyboardInterrupt

    assert log.events[-1] == ("finished", "pm", "interrupted", False)


def test_secrets_in_a_failure_are_not_passed_on() -> None:
    log = Log()
    token = "glpat-" + "a" * 20

    with pytest.raises(RuntimeError):
        with reported_step(log, "pm", "Cloning"):
            raise RuntimeError(f"clone failed for https://oauth2:{token}@gitlab.com/x.git")

    assert token not in str(log.events[-1][2])


def test_without_an_observer_nothing_happens_and_the_body_runs() -> None:
    ran: list[int] = []

    with reported_step(None, "pm", "Cloning") as step:
        step.result = "ignored"
        ran.append(1)

    assert ran == [1]


def test_an_observer_that_breaks_changes_nothing() -> None:
    class Breaks(ProgressSink):
        def step_started(self, stage: str, text: str) -> None:
            raise RuntimeError("display crashed")

        def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
            raise RuntimeError("display crashed")

    ran: list[int] = []

    with reported_step(Breaks(), "pm", "Cloning"):
        ran.append(1)
    with pytest.raises(ValueError, match="real error"):
        with reported_step(Breaks(), "pm", "Cloning"):
            raise ValueError("real error")  # the step's own error, not the display's

    assert ran == [1]
