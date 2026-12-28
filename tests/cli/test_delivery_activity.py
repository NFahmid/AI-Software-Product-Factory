"""The delivery screen shows what the coding agent, the CI checks and the Reviewer are doing.

Engineering used to show a spinner and a phase bar for minutes. Now it lists the steps (clone,
install, tests, the agent) with their results, the agent's recent file edits and commands as they
happen, and keeps a log of it all after the stage ends.
"""

from __future__ import annotations

from rich.console import Console

from gtaf_factory.cli.format import UNICODE_GLYPHS
from gtaf_factory.cli.ui.delivery_view import DeliveryView
from gtaf_factory.cli.ui.tracker import PipelineTracker
from gtaf_factory.database.models.workflow import WorkflowState
from tests.cli.test_interrupts_stream_app import view


def delivery(plain: bool = False):  # type: ignore[no-untyped-def]
    stream, out, clock, console = view(plain=plain)
    tracker = PipelineTracker(UNICODE_GLYPHS)
    tracker.sync(WorkflowState.ENGINEERING_RUNNING)
    return (
        DeliveryView(console, UNICODE_GLYPHS, tracker, stream, plain=plain),
        stream,
        clock,
        console,
        out,
    )


def drawn(v: DeliveryView, console: Console) -> str:
    with console.capture() as capture:
        console.print(v.render())
    return capture.get()


def test_the_finished_steps_and_the_running_one_are_listed_under_the_pipeline() -> None:
    v, stream, clock, console, _ = delivery()
    stream.step_started("engineering", "Installing dependencies: npm ci in frontend")
    clock.now += 41
    stream.step_finished("engineering", "installed")
    stream.step_started("engineering", "The coding agent (m) is implementing the story")
    clock.now += 75

    shown = drawn(v, console)

    assert "Installing dependencies: npm ci in frontend" in shown and "installed" in shown
    assert "(41s)" in shown
    assert "The coding agent (m) is implementing the story" in shown and "1m 15s" in shown
    assert shown.index("installed") < shown.index("is implementing")


def test_the_agents_files_and_commands_appear_as_they_happen() -> None:
    v, stream, clock, console, _ = delivery()
    stream.step_started("engineering", "The coding agent is working")
    stream.activity("engineering", "read", "backend/api/views.py")
    stream.activity("engineering", "edit", "frontend/src/Nav.tsx", "+12 -3")
    stream.activity("engineering", "run", "npm test -- Nav", "exit 1 · 14s")
    stream.activity("engineering", "note", "Now fixing the failing test")
    stream.activity("engineering", "usage", "3 model steps · 31,200 tokens in · 2,900 out", "$0.12")

    shown = drawn(v, console)

    assert "edit  frontend/src/Nav.tsx" in shown and "+12 -3" in shown
    assert "read  backend/api/views.py" in shown
    assert "run   npm test -- Nav" in shown and "exit 1" in shown
    assert '"Now fixing the failing test"' in shown
    assert "3 tool calls" in shown and "1 file changed" in shown
    assert "31,200 tokens in" in shown and "2,900 out" in shown
    assert "model steps" not in shown  # the counts line leaves the step number out


def test_only_the_latest_activity_is_shown_but_all_files_are_counted() -> None:
    v, stream, _, console, _ = delivery()
    stream.step_started("engineering", "The coding agent is working")
    for i in range(30):
        stream.activity("engineering", "edit", f"src/file{i}.py", "+1 -0")

    shown = drawn(v, console)

    assert "src/file29.py" in shown and "src/file0.py" not in shown
    assert "30 files changed" in shown


def test_a_quiet_agent_is_called_out_so_a_slow_model_looks_different_from_a_stuck_run() -> None:
    v, stream, clock, console, _ = delivery()
    stream.step_started("engineering", "The coding agent is working")
    stream.activity("engineering", "read", "a.py")
    clock.now += 3
    assert "nothing reported" not in drawn(v, console)

    clock.now += 40

    assert "nothing reported for 43s" in drawn(v, console)


def test_other_stages_steps_are_not_mixed_into_the_running_stage() -> None:
    v, stream, _, console, _ = delivery()
    stream.step_started("ci", "Running the repository's 2 check(s)")
    stream.step_finished("ci", "all required checks passed")
    stream.step_started("engineering", "Committing the change on the branch")

    shown = drawn(v, console)

    assert "Committing the change" in shown and "all required checks passed" not in shown


def test_the_ci_step_shows_the_checks_as_they_start_and_finish() -> None:
    v, stream, _, console, _ = delivery()
    v.tracker.sync(WorkflowState.CI_RUNNING)
    stream.step_started("ci", "Running the repository's 2 check(s) in the sandbox: lint, test")
    stream.line("ci", "running lint: npm run lint in frontend")
    stream.line("ci", "lint: passed (4s)")
    stream.line("ci", "running test: npm test in frontend")

    shown = drawn(v, console)

    assert "lint: passed (4s)" in shown and "running test: npm test in frontend" in shown


def test_after_the_stage_a_log_of_what_was_done_stays_on_screen() -> None:
    v, stream, clock, console, out = delivery()
    stream.step_started("engineering", "Cloning the repository")
    clock.now += 3
    stream.step_finished("engineering", "on ai-factory/US-1, from main")
    stream.step_started("engineering", "The coding agent is implementing the story")
    stream.activity("engineering", "edit", "a.py", "+4 -1")
    stream.activity("engineering", "write", "b.py", "9 lines")
    stream.activity("engineering", "usage", "2 model steps · 5,000 tokens in · 400 out", "$0.05")
    stream.step_finished("engineering", "2 files changed")

    v.stage_log("engineering")
    text = " ".join(out.getvalue().split())

    assert "Engineering: what was done" in text
    assert "Cloning the repository" in text and "on ai-factory/US-1, from main" in text
    assert "Coding agent:" in text and "2 files changed" in text
    assert "a.py +4 -1" in text and "b.py 9 lines" in text
    assert "estimated cost $0.05" in text


def test_the_log_is_printed_once_and_the_next_iteration_starts_clean() -> None:
    v, stream, _, console, out = delivery()
    stream.step_started("engineering", "Cloning the repository")
    stream.step_finished("engineering", "done")
    stream.activity("engineering", "edit", "a.py")
    v.stage_log("engineering")
    first = out.getvalue()

    v.stage_log("engineering")

    assert out.getvalue() == first
    assert "a.py" not in drawn(v, console)


def test_a_stage_that_ended_without_its_card_is_still_logged_when_the_view_stops() -> None:
    v, stream, _, _, out = delivery()
    v.start()
    stream.step_started("engineering", "Installing dependencies: npm ci")
    stream.step_finished("engineering", "failed (exit code 1)", ok=False)

    v.stop()

    assert "failed (exit code 1)" in out.getvalue()


def test_plain_mode_prints_each_activity_as_a_line_and_the_log_adds_only_the_summary() -> None:
    v, stream, _, _, out = delivery(plain=True)
    stream.step_started("engineering", "Cloning the repository")
    stream.activity("engineering", "edit", "frontend/src/Nav.tsx", "+12 -3")
    stream.activity("engineering", "run", "npm test", "14s")
    stream.step_finished("engineering", "done")
    before = out.getvalue()

    v.stage_log("engineering")
    text = out.getvalue()

    assert "edit  frontend/src/Nav.tsx  +12 -3" in before
    assert "run   npm test  14s" in before
    assert text.count("Cloning the repository") == before.count("Cloning the repository")
    assert "Coding agent:" in text
