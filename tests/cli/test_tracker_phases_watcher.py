"""The pipeline tracker, the engineering phases and the database watcher."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy.orm import Session

from gtaf_factory.cli import watcher as watcher_module
from gtaf_factory.cli.format import ASCII_GLYPHS, UNICODE_GLYPHS
from gtaf_factory.cli.phases import current_run_events, phase_statuses
from gtaf_factory.cli.queries import active_workflows
from gtaf_factory.cli.ui.tracker import DONE, FAILED, PENDING, RUNNING, PipelineTracker
from gtaf_factory.cli.watcher import Snapshot, WorkflowWatcher, poll
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.state_machine.intervention import base_iteration_limit
from tests.review_loop.support import make_loop_env, review_passed

S = WorkflowState


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


# ----- phases -----------------------------------------------------------------------------


def test_no_run_means_every_phase_is_pending() -> None:
    assert {p.status for p in phase_statuses([], started=False)} == {"pending"}


def test_the_first_unfinished_phase_is_the_one_running() -> None:
    statuses = phase_statuses(
        ["workspace_created", "branch_created", "setup_skipped", "baseline_tests"]
    )
    assert [(p.key, p.status) for p in statuses] == [
        ("clone", "done"),
        ("setup", "done"),
        ("baseline", "done"),
        ("opencode", "running"),
        ("post", "pending"),
        ("commit", "pending"),
        ("push", "pending"),
    ]


def test_a_finished_run_has_every_phase_done_and_a_skipped_push_counts() -> None:
    events = [
        "branch_created",
        "setup_done",
        "baseline_tests",
        "harness_finished",
        "post_run_tests",
        "commit",
    ]
    assert [p.status for p in phase_statuses([*events, "push_skipped"])] == ["done"] * 7
    assert phase_statuses(events)[-1].status == "running"


def test_only_the_newest_run_counts() -> None:
    named = [
        ("workspace_created", "run-1"),
        ("branch_created", "run-1"),
        ("harness_finished", "run-1"),
        ("workspace_created", "run-2"),
        ("branch_created", "run-2"),
        ("stray", "run-1"),  # an old run's late event is not mixed in
    ]
    assert current_run_events(named) == ["workspace_created", "branch_created"]


# ----- tracker ----------------------------------------------------------------------------


def tracker(clock: Clock | None = None, glyphs=UNICODE_GLYPHS) -> PipelineTracker:  # type: ignore[no-untyped-def]
    return PipelineTracker(glyphs, clock=clock or Clock())


def statuses(t: PipelineTracker) -> dict[str, str]:
    return {
        key: t.status(key)
        for key in ("pm", "approval", "design", "engineering", "ci", "review", "mr")
    }


def test_each_state_puts_the_stages_before_it_done_and_after_it_pending() -> None:
    t = tracker()
    t.sync(S.AWAITING_PRODUCT_APPROVAL)
    assert statuses(t) == {
        "pm": DONE,
        "approval": RUNNING,
        "design": PENDING,
        "engineering": PENDING,
        "ci": PENDING,
        "review": PENDING,
        "mr": PENDING,
    }
    t.sync(S.CI_RUNNING)
    assert statuses(t)["engineering"] == DONE and statuses(t)["ci"] == RUNNING
    t.sync(S.AWAITING_HUMAN_REVIEW)
    assert set(statuses(t).values()) == {DONE}


def test_a_correction_sends_ci_and_review_back_to_pending() -> None:
    t = tracker()
    t.sync(S.REVIEW_RUNNING)
    t.sync(S.CHANGES_REQUIRED)
    assert statuses(t)["engineering"] == RUNNING
    assert statuses(t)["ci"] == PENDING and statuses(t)["review"] == PENDING


def test_a_failed_stage_is_marked_failed() -> None:
    t = tracker()
    t.sync(S.ENGINEERING_RUNNING)
    t.sync(S.FAILED, failed=True)
    assert t.status("engineering") == FAILED


def test_elapsed_time_is_per_stage_and_accumulates_over_revisits() -> None:
    clock = Clock()
    t = tracker(clock)
    t.sync(S.ENGINEERING_RUNNING)
    clock.now = 30
    t.sync(S.CI_RUNNING)  # engineering done after 30 s
    clock.now = 40
    t.sync(S.CHANGES_REQUIRED)  # ci ran for 10 s, engineering restarts
    clock.now = 55
    assert t.elapsed("ci") == 10
    assert t.elapsed("engineering") == 30 + 15
    assert t.elapsed("mr") is None  # never started


def test_render_shows_symbols_names_times_and_the_loop_counter() -> None:
    clock = Clock()
    t = tracker(clock)
    t.iteration, t.max_iterations = 2, 3
    t.sync(S.CI_RUNNING)
    clock.now = 75
    text = t.render().plain
    assert "✓ Engineering" in text and "● CI 1m 15s" in text and "○ Review" in text
    assert "Review loop 2/3" in text
    ascii_text = tracker(clock, ASCII_GLYPHS)
    ascii_text.sync(S.CI_RUNNING)
    assert "* CI" in ascii_text.render().plain and "v Engineering" in ascii_text.render().plain


# ----- watcher ----------------------------------------------------------------------------


def test_poll_reports_the_state_the_loop_position_and_the_engineering_phases(
    tmp_path: Path, db: Session
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    before = poll(db, loop.workflow_id)
    assert before.state is S.READY_FOR_IMPLEMENTATION and before.loop_position == 1
    assert before.allowed == base_iteration_limit()  # the shipped policy
    assert {p.status for p in before.phases} == {"pending"}

    loop.engineering.run(loop.workflow_id)
    after = poll(db, loop.workflow_id)
    assert after.state is S.CI_RUNNING
    assert [p.status for p in after.phases] == ["done"] * 7


def test_the_watcher_thread_polls_and_stops(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: list[Snapshot] = []
    ticked = threading.Event()
    snapshot = Snapshot(state=S.CI_RUNNING, loop_position=1, allowed=3, phases=[])

    @contextmanager
    def session():  # type: ignore[no-untyped-def]
        yield None

    def fake_poll(db, workflow_id, policy=None):  # type: ignore[no-untyped-def]
        return snapshot

    monkeypatch.setattr(watcher_module, "poll", fake_poll)

    def on_snapshot(value: Snapshot) -> None:
        seen.append(value)
        ticked.set()

    w = WorkflowWatcher(Workflow().workflow_id, session, on_snapshot, interval=0.05)  # type: ignore[arg-type]
    w.start()
    assert ticked.wait(2)
    w.stop()
    count = len(seen)
    assert count >= 1 and w._thread is not None and not w._thread.is_alive()


def test_a_failing_poll_does_not_end_the_watch(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    calls: list[int] = []
    done = threading.Event()

    @contextmanager
    def session():  # type: ignore[no-untyped-def]
        yield None

    def flaky(db, workflow_id, policy=None):  # type: ignore[no-untyped-def]
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("a blip")
        done.set()
        return Snapshot(S.NEW, 1, 3)

    monkeypatch.setattr(watcher_module, "poll", flaky)
    w = WorkflowWatcher(Workflow().workflow_id, session, lambda s: None, interval=0.05)  # type: ignore[arg-type]
    w.start()
    assert done.wait(2)
    w.stop()


# ----- the resume list --------------------------------------------------------------------


def test_a_failed_workflow_is_listed_only_when_an_engineering_run_can_be_resumed(
    tmp_path: Path, db: Session
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ordinary = Workflow(name="failed before engineering", created_by="t")
    ordinary.current_state = S.FAILED
    db.add(ordinary)
    db.flush()
    loop.engineering.run(loop.workflow_id)  # leaves an engineering checkpoint
    loop.workflow.current_state = S.FAILED
    db.flush()

    listed = {row.workflow_id for row in active_workflows(db, limit=200)}
    assert loop.workflow_id in listed
    assert ordinary.workflow_id not in listed
    everything = {row.workflow_id for row in active_workflows(db, limit=200, include_terminal=True)}
    assert ordinary.workflow_id in everything
