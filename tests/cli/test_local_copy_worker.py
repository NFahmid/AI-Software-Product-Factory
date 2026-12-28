"""The background worker for before/after screenshots (P3-WU-4, NFR-LC-5)."""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.local_copy_worker import ShotWorker
from gtaf_factory.cli.shots import queue_shots, shot_worker, stop_shot_worker
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.sandbox.reaper import reap_run_containers
from tests.cli.support import ENTER
from tests.cli.test_delivery import state_of
from tests.cli.test_local_copy_delivery import LIVE, make_service, stack_factory
from tests.review_loop.support import make_loop_env, review_changes_required, review_passed

WF, OTHER = uuid.uuid4(), uuid.uuid4()


class FakeService:
    """Records captures; a capture can be held until the test lets it go or made to fail."""

    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, int]] = []
        self.gate: threading.Event | None = None
        self.started = threading.Event()
        self.fail_on: set[int] = set()

    def capture_iteration(self, workflow_id: uuid.UUID, iteration: int) -> str:
        self.calls.append((workflow_id, iteration))
        self.started.set()
        if self.gate is not None:
            self.gate.wait(30)
        if iteration in self.fail_on:
            raise RuntimeError("boom")
        return f"done-{iteration}"


def wait_for(condition, timeout: float = 10.0) -> None:  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


# ----- the queue ------------------------------------------------------------------------------


def test_captures_run_one_at_a_time_in_order() -> None:
    service = FakeService()
    worker = ShotWorker(service)
    worker.enqueue(WF, 1)
    worker.enqueue(OTHER, 1)
    assert worker.wait_idle(10)
    assert service.calls == [(WF, 1), (OTHER, 1)]
    assert [outcome for _, _, outcome in worker.completed] == ["done-1", "done-1"]
    worker.stop()


def test_a_newer_iteration_replaces_an_older_queued_one_but_not_a_running_one() -> None:
    service = FakeService()
    service.gate = threading.Event()
    worker = ShotWorker(service)
    worker.enqueue(WF, 1)
    assert service.started.wait(10)  # iteration 1 is running (held at the gate)
    worker.enqueue(WF, 2)
    worker.enqueue(OTHER, 1)
    worker.enqueue(WF, 3)  # replaces the queued iteration 2
    assert worker.pending == 3  # the running one, OTHER's, and WF 3
    service.gate.set()
    assert worker.wait_idle(10)
    assert service.calls == [(WF, 1), (OTHER, 1), (WF, 3)]
    worker.stop()


def test_a_failing_capture_does_not_stop_the_worker() -> None:
    service = FakeService()
    service.fail_on = {1}
    worker = ShotWorker(service)
    worker.enqueue(WF, 1)
    worker.enqueue(OTHER, 2)  # another workflow: a newer iteration would replace WF's queued one
    assert worker.wait_idle(10)
    assert [(wf, n, out) for wf, n, out in worker.completed] == [
        (WF, 1, None),
        (OTHER, 2, "done-2"),
    ]
    worker.stop()


def test_the_result_callback_is_called_and_its_failure_is_contained() -> None:
    seen: list[tuple[uuid.UUID, int, Any]] = []

    def on_result(wf: uuid.UUID, iteration: int, outcome: Any) -> None:
        seen.append((wf, iteration, outcome))
        raise RuntimeError("callback boom")

    worker = ShotWorker(FakeService(), on_result=on_result)
    worker.enqueue(WF, 1)
    worker.enqueue(OTHER, 2)
    assert worker.wait_idle(10)
    wait_for(lambda: len(seen) == 2)
    worker.stop()


# ----- stopping -------------------------------------------------------------------------------


def test_stopping_gives_a_running_capture_its_grace_then_removes_its_containers() -> None:
    service = FakeService()
    service.gate = threading.Event()  # never set: the capture hangs
    reaped: list[uuid.UUID] = []
    worker = ShotWorker(service, exit_grace_seconds=0.3, reap=reaped.append)
    worker.enqueue(WF, 1)
    assert service.started.wait(10)
    worker.enqueue(OTHER, 1)  # queued, never started
    started = time.monotonic()
    worker.stop()
    assert 0.25 <= time.monotonic() - started < 10
    assert reaped == [WF] and service.calls == [(WF, 1)]
    service.gate.set()  # let the stuck thread end


def test_a_capture_that_finishes_within_the_grace_is_not_reaped() -> None:
    service = FakeService()
    service.gate = threading.Event()
    reaped: list[uuid.UUID] = []
    worker = ShotWorker(service, exit_grace_seconds=10, reap=reaped.append)
    worker.enqueue(WF, 1)
    assert service.started.wait(10)
    threading.Timer(0.2, service.gate.set).start()
    worker.stop()
    assert reaped == [] and worker.completed[0][2] == "done-1"


def test_stopping_an_idle_or_unused_worker_is_instant_and_final() -> None:
    worker = ShotWorker(FakeService())
    worker.stop()  # never started
    worker.enqueue(WF, 1)  # ignored: stopped
    assert worker.pending == 0
    busy = ShotWorker(FakeService())
    busy.enqueue(WF, 1)
    busy.wait_idle(10)
    started = time.monotonic()
    busy.stop()
    assert time.monotonic() - started < 5


# ----- container removal ----------------------------------------------------------------------


class FakeDocker:
    def __init__(self, rows: list[dict[str, str]]) -> None:
        self.rows = rows
        self.removed: list[str] = []

    def list_labelled(self, label: str) -> list[dict[str, str]]:
        return self.rows

    def remove(self, name: str) -> None:
        self.removed.append(name)


def row(name: str, workflow: str, run: str) -> dict[str, str]:
    labels = (
        f"ai-factory.sandbox=true,ai-factory.workflow_id={workflow},ai-factory.run_id={run},"
        "ai-factory.created_at=1"
    )
    return {"Names": name, "Labels": labels}


def test_only_the_workflows_shot_containers_are_removed() -> None:
    docker = FakeDocker(
        [
            row("ai-factory-sbx-1", "wf-a", "shots-after-1"),
            row("ai-factory-sbx-2", "wf-a", "shots-before-2"),
            row("ai-factory-sbx-3", "wf-a", "eng-9"),  # the same workflow's engineering run
            row("ai-factory-sbx-4", "wf-b", "shots-after-3"),  # another workflow's capture
            row("not-ours-5", "wf-a", "shots-after-4"),  # wrong name prefix
        ]
    )
    removed = reap_run_containers(docker, "wf-a", "shots-")
    assert removed == ["ai-factory-sbx-1", "ai-factory-sbx-2"] == docker.removed


# ----- in the CLI -----------------------------------------------------------------------------


def test_the_worker_is_created_once_and_a_session_without_one_queues_nothing(
    make_ctx, terminal
) -> None:
    assert queue_shots(make_ctx(), WF, 1) is False
    created: list[ShotWorker] = []

    def factory() -> ShotWorker:
        worker = ShotWorker(FakeService())
        created.append(worker)
        return worker

    ctx = make_ctx(shot_worker_factory=factory)
    assert queue_shots(ctx, WF, 1) and queue_shots(ctx, WF, 2)
    assert len(created) == 1 and shot_worker(ctx) is created[0]
    assert terminal.output.count("Screenshots:") == 1  # said once per workflow
    created[0].wait_idle(10)
    stop_shot_worker(ctx)
    stop_shot_worker(ctx)
    assert ctx.shot_worker is None


def test_a_worker_that_cannot_be_made_is_one_line_and_never_retried(make_ctx, terminal) -> None:
    calls: list[int] = []

    def factory() -> ShotWorker:
        calls.append(1)
        raise RuntimeError("no docker")

    ctx = make_ctx(shot_worker_factory=factory)
    assert queue_shots(ctx, WF, 1) is False and queue_shots(ctx, WF, 2) is False
    assert calls == [1] and terminal.output.count("Screenshots are not available") == 1


def test_the_delivery_queues_each_iteration_and_never_waits_for_the_capture(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    service = make_service(db, loop, tmp_path / "copies")
    capture = FakeService()
    capture.gate = threading.Event()  # every capture hangs until the delivery is over
    worker = ShotWorker(capture, exit_grace_seconds=0.2)
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        local_copies=lambda: service,
        shot_worker_factory=lambda: worker,
    )

    started = time.monotonic()
    WorkflowDriver(ctx).drive(loop.workflow_id)
    elapsed = time.monotonic() - started

    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED
    assert capture.started.wait(5)
    assert elapsed < 120  # the delivery finished while the first capture was still held
    assert worker.running is not None or worker.pending > 0
    capture.gate.set()
    worker.wait_idle(20)
    stop_shot_worker(ctx)
    assert [n for _, n in capture.calls][0] == 1
    assert {wf for wf, _ in capture.calls} == {loop.workflow_id}
    assert terminal.output.count("Screenshots:") == 1


def test_without_local_copies_nothing_is_queued(
    tmp_path: Path, db: Session, make_ctx, policy
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    capture = FakeService()
    worker = ShotWorker(capture)
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        shot_worker_factory=lambda: worker,
    )
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert capture.calls == [] and ctx.shot_worker is None
    worker.stop()
