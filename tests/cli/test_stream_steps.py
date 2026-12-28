"""The stage panel names each concrete step, its result and its time, and the model call exactly.

The panel used to say only "waiting for the model" from the first second of a stage, even while
the factory was cloning a repository or measuring it. Now every step says what it does and to what.
"""

from __future__ import annotations

from tests.cli.test_interrupts_stream_app import rendered, view


def test_a_running_step_says_what_it_is_doing_and_for_how_long() -> None:
    v, _, clock, console = view()
    v.step_started("repo_profile", "Cloning demo/app (branch 'main', latest commit only)")
    clock.now += 7

    shown = rendered(v, console)

    assert "Cloning demo/app (branch 'main', latest commit only)" in shown
    assert "7s" in shown
    assert "waiting for the model" not in shown  # no model call is running


def test_a_finished_step_stays_listed_with_its_result_and_time() -> None:
    v, _, clock, console = view()
    v.step_started("repo_profile", "Reading the latest commit of 'main' on GitLab")
    clock.now += 2
    v.step_finished("repo_profile", "a8ac21e3")
    v.step_started("repo_profile", "Cloning demo/app")
    clock.now += 3

    shown = rendered(v, console)

    assert "Reading the latest commit of 'main' on GitLab" in shown
    assert "a8ac21e3" in shown and "(2s)" in shown
    assert "Cloning demo/app" in shown  # the running one is below the finished one
    assert shown.index("a8ac21e3") < shown.index("Cloning demo/app")


def test_a_failed_step_shows_why() -> None:
    v, _, _, console = view()
    v.step_started("repo_profile", "Verifying read access to the repository on GitLab")
    v.step_finished("repo_profile", "project not found", ok=False)

    shown = rendered(v, console)

    assert "project not found" in shown
    assert "✗" in shown  # the failed mark


def test_the_wait_for_the_model_names_the_agent_the_model_and_the_task() -> None:
    v, _, clock, console = view()
    v.step_finished("repo_profile", "x")  # nothing open: ignored
    v.attempt_started("repo_profile", 1, 5, "deepseek/x")
    clock.now += 90

    shown = rendered(v, console)

    assert "Repo Profile Agent" in shown and "deepseek/x" in shown
    assert "waiting for the model to describe the repository" in shown
    assert "1m 30s" in shown and "nothing received yet" in shown
    assert "Attempt 1/5" in shown


def test_the_pm_agent_wait_names_its_task_too() -> None:
    v, _, _, console = view()
    v.attempt_started("pm", 1, 5, "m")

    assert "waiting for the model to write the opportunity and the user story" in rendered(
        v, console
    )


def test_a_check_after_the_model_call_replaces_the_wait_and_hides_the_old_answer() -> None:
    v, _, clock, console = view()
    v.attempt_started("pm", 1, 5, "m")
    v.token("SECRET-ANSWER-TEXT")
    assert "SECRET-ANSWER-TEXT" in rendered(v, console)

    v.step_started("pm", "Checking the answer of attempt 1: JSON, schemas, grounding")
    clock.now += 4
    shown = rendered(v, console)

    assert "Checking the answer of attempt 1" in shown and "4s" in shown
    assert "SECRET-ANSWER-TEXT" not in shown
    assert "writing" not in shown


def test_the_title_names_the_stage_while_a_step_runs_and_the_agent_during_its_call() -> None:
    v, _, _, console = view()
    v.step_started("repo_profile", "Cloning demo/app")
    assert "PM stage: understanding the repository" in rendered(v, console)

    v.step_finished("repo_profile", "commit abc")
    v.attempt_started("repo_profile", 1, 5, "deepseek/x")
    shown = rendered(v, console)
    assert "Repo Profile Agent" in shown and "understanding the repository" not in shown


def test_text_a_terminal_may_mis_measure_is_not_shown_in_a_step() -> None:
    v, _, _, console = view()
    v.step_started("pm", "Checking the answer")
    v.step_finished("pm", "rejected: field " + "আবূ" + " is missing", ok=False)

    shown = rendered(v, console)

    assert "rejected: field ? is missing" in shown
    assert "আ" not in shown


def test_only_the_last_steps_are_listed_and_the_rest_are_counted() -> None:
    v, _, _, console = view()
    for i in range(14):
        v.step_started("pm", f"step number {i}")
        v.step_finished("pm", "done")

    shown = rendered(v, console)

    assert "step number 13" in shown and "step number 4" in shown
    assert "step number 0" not in shown
    assert "4 earlier step(s) not shown" in shown


def test_plain_mode_prints_each_step_when_it_starts_and_when_it_ends() -> None:
    v, out, clock, _ = view(plain=True)
    v.start()
    v.step_started("repo_profile", "Cloning demo/app")
    printed_at_start = out.getvalue()
    clock.now += 3
    v.step_finished("repo_profile", "commit abc12345")

    assert "Cloning demo/app" in printed_at_start  # visible at once: a hang shows its last step
    final = out.getvalue()
    assert "commit abc12345" in final and "(3s)" in final


def test_a_stopped_live_panel_leaves_what_was_done_on_screen() -> None:
    v, out, clock, _ = view()
    v.start()
    v.step_started("repo_profile", "Cloning demo/app")
    clock.now += 2
    v.step_finished("repo_profile", "commit abc12345")
    v.step_started("repo_profile", "Measuring the repository")  # still running when it stops
    v.stop()

    text = out.getvalue()

    assert "what was done" in text
    assert "Cloning demo/app" in text and "commit abc12345" in text
    assert "Measuring the repository" in text and "did not finish" in text
    v.stop()
    assert out.getvalue().count("what was done") == 1  # printed once


def test_the_lines_of_a_running_step_show_under_it_the_last_few_only() -> None:
    v, _, _, console = view()
    v.step_started("environment", "Building the sandbox image ai-factory-node-npm:0.2.0")
    for n in range(1, 10):
        v.line("environment", f"#{n} [step {n}/9] RUN something")

    shown = rendered(v, console)

    assert "Setting up the environment" in shown
    assert "#9 [step 9/9]" in shown and "#4 [step 4/9]" in shown
    assert "#3 [step 3/9]" not in shown  # only the last six lines stay


def test_the_lines_go_when_the_step_ends() -> None:
    v, _, _, console = view()
    v.step_started("environment", "Installing backend packages")
    v.line("environment", "Collecting Django==5.2.8")
    v.step_finished("environment", "installed")

    shown = rendered(v, console)

    assert "installed" in shown and "Collecting Django" not in shown
