"""The automation service: takes ready backlog tasks one by one, settles each from its workflow,
retries temporary pauses, keeps to its limits, survives a dead service and stops when switched off.

The workflow loop itself is replaced by a fake driver that moves the workflow to the state a real
run would end in (the driver is covered by the CLI tests); ClickUp is a fake transport.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy.orm import Session

from gtaf_factory.automation import intake, switch
from gtaf_factory.automation.decider import Decision
from gtaf_factory.automation.limits import defaults
from gtaf_factory.automation.service import AutomationService, DriveOutcome
from gtaf_factory.database.models.automation import AutomationTask
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.integrations.clickup.client import ClickUpClient
from tests.automation.conftest import PERSON, make_repo
from tests.automation.test_intake import BACKLOG, FakeClickUp, settings, task

NOW = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)


class FakeDriver:
    """Ends each workflow in the next scripted state, as a real run would."""

    def __init__(self, db: Session, script: list[Any]) -> None:
        self.db = db
        self.script = list(script)
        self.calls: list[uuid.UUID] = []

    def __call__(self, task: AutomationTask, authority: Any, limits: Any, ref: dict, stop: Any):
        self.calls.append(task.task_id)
        step = self.script.pop(0)
        state, outcome = step if isinstance(step, tuple) else (step, DriveOutcome())
        workflow = self.db.get(Workflow, task.workflow_id)
        workflow.current_state = state
        self.db.flush()
        return outcome


@pytest.fixture()
def env(db: Session, monkeypatch: pytest.MonkeyPatch) -> Any:
    @contextmanager
    def session() -> Iterator[Session]:
        yield db

    conn = make_repo(db, backlog=BACKLOG)
    switch.enable(db, actor=PERSON)
    fake = FakeClickUp([task("t1", priority="2", created=1), task("t2", priority="2", created=2)])

    def client_factory(_db: Session) -> ClickUpClient:
        c = ClickUpClient(settings(), transport=httpx.MockTransport(fake), sleep=lambda _s: None)
        c.allow_intake_list(BACKLOG)
        for tid in fake.tasks:
            c.allow_intake_task(tid)
        return c

    def workflow_factory(db_: Session, t: AutomationTask, request: Any) -> uuid.UUID:
        wf = Workflow(
            name=request.title,
            created_by="automation",
            current_state=WorkflowState.NEW,
            repo_connection_id=t.repo_connection_id,
        )
        db_.add(wf)
        db_.flush()
        return wf.workflow_id

    clock = {"now": NOW}

    def make(script: list[Any], mr_sync: Any = None) -> AutomationService:
        driver = FakeDriver(db, script)
        svc = AutomationService(
            session,
            runner_id="svc-1",
            driver=driver,
            client_factory=client_factory,
            workflow_factory=workflow_factory,
            clock=lambda: clock["now"],
            mr_sync=mr_sync or (lambda _db, _ids: []),  # never GitLab in tests
            mr_sync_seconds=0,
        )
        svc.fake_driver = driver  # type: ignore[attr-defined]
        return svc

    return type("Env", (), {"db": db, "conn": conn, "fake": fake, "make": make, "clock": clock})


def _tasks(db: Session) -> list[AutomationTask]:
    return list(
        db.query(AutomationTask).order_by(AutomationTask.created_at, AutomationTask.clickup_task_id)
    )


def _puts(fake: FakeClickUp) -> list[tuple[str, bytes]]:
    return [(r.url.path, r.content) for r in fake.requests if r.method == "PUT"]


def test_off_means_only_a_heartbeat(env: Any) -> None:
    switch.disable(env.db, actor=PERSON)
    svc = env.make([])
    assert svc.step().action == "off"
    assert switch.state(env.db).runner_status.startswith("idle: full automation is off")
    assert env.fake.requests == []


def test_a_ready_task_runs_to_a_draft_mr_and_clickup_is_told(env: Any) -> None:
    decision = Decision(uuid.uuid4(), "product_approval", "approved", "user stories approved")
    svc = env.make([(WorkflowState.AWAITING_HUMAN_REVIEW, DriveOutcome(decisions=[decision]))])

    result = svc.step()

    assert result.action == "mr_ready"
    [t1] = _tasks(env.db)
    assert t1.clickup_task_id == "t1" and t1.state == "MR_READY" and t1.claimed_by is None
    statuses = [c for _p, c in _puts(env.fake)]
    assert b"ai: in progress" in statuses[0] and b"ai: mr ready" in statuses[-1]
    comments = [r.content.decode() for r in env.fake.requests if r.method == "POST"]
    assert any("Draft merge request ready" in c and "product_approval" in c for c in comments)


def test_one_task_per_repository_at_a_time_then_the_next(env: Any) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.AWAITING_HUMAN_REVIEW])
    svc.step()
    svc.step()
    assert [t.clickup_task_id for t in _tasks(env.db)] == ["t1", "t2"]


def test_a_temporary_pause_is_retried_later_then_fails_after_the_limit(env: Any) -> None:
    paused = (WorkflowState.REVIEW_RUNNING, DriveOutcome(paused=True, stop_reason="Review paused"))
    svc = env.make([paused, paused])
    switch.set_limit(env.db, actor=PERSON, name="max_transient_retries", value=1)

    assert svc.step().action == "waiting_retry"
    [t1] = _tasks(env.db)
    assert t1.retries == 1 and t1.retry_at == NOW + timedelta(minutes=5)

    # not due yet: the second ready task is not taken either (one open task per repository)
    assert svc.step().action == "idle"
    env.clock["now"] = NOW + timedelta(minutes=6)
    assert svc.step().action == "failed"
    assert _tasks(env.db)[0].state == "FAILED"


def test_a_failed_workflow_fails_the_task_with_the_reason(env: Any) -> None:
    svc = env.make(
        [(WorkflowState.FAILED, DriveOutcome(stop_reason="the correction loop was used up"))]
    )
    assert svc.step().action == "failed"
    [t1] = _tasks(env.db)
    assert t1.state == "FAILED" and "correction loop" in t1.last_error
    comments = [r.content.decode() for r in env.fake.requests if r.method == "POST"]
    assert any("stopped working on this task" in c for c in comments)


def test_a_workflow_left_waiting_fails_the_task_rather_than_wait_for_a_person(env: Any) -> None:
    svc = env.make([(WorkflowState.HUMAN_INTERVENTION_REQUIRED, DriveOutcome(stop_reason="x"))])
    assert svc.step().action == "failed"


def test_switching_off_mid_task_leaves_it_to_resume_later(env: Any) -> None:
    db = env.db

    class OffDriver(FakeDriver):
        def __call__(self, task: AutomationTask, *a: Any) -> DriveOutcome:
            switch.disable(db, actor=PERSON)
            workflow = db.get(Workflow, task.workflow_id)
            workflow.current_state = WorkflowState.ENGINEERING_RUNNING
            return DriveOutcome(stop_reason="full automation may not decide: off")

    svc = env.make([])
    svc.driver = OffDriver(db, [])
    svc.step()
    [t1] = _tasks(db)
    assert t1.state == "RUNNING" and t1.claimed_by is None and "turned off" in t1.last_error

    # turned on again: the same task goes on first, before any new one is taken
    switch.enable(db, actor=PERSON)
    svc.driver = FakeDriver(db, [WorkflowState.AWAITING_HUMAN_REVIEW])
    assert svc.step().task_id == t1.task_id
    assert db.get(AutomationTask, t1.task_id).state == "MR_READY"


def test_a_dead_services_task_is_taken_over(env: Any) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW])
    session = switch.active_session(env.db)
    wf = Workflow(
        name="x",
        created_by="a",
        current_state=WorkflowState.ENGINEERING_RUNNING,
        repo_connection_id=env.conn.connection_id,
    )
    env.db.add(wf)
    env.db.flush()
    stale = AutomationTask(
        clickup_task_id="t1",
        clickup_list_id=BACKLOG,
        title="old",
        workflow_id=wf.workflow_id,
        repo_connection_id=env.conn.connection_id,
        session_id=session.session_id,
        state="RUNNING",
        claimed_by="svc-dead",
        heartbeat_at=NOW - timedelta(hours=1),
    )
    env.db.add(stale)
    env.db.flush()
    assert svc.step().task_id == stale.task_id
    assert env.db.get(AutomationTask, stale.task_id).state == "MR_READY"


def test_daily_budget_and_open_mr_limits_stop_new_tasks(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW])
    switch.set_limit(env.db, actor=PERSON, name="max_open_mrs_per_repo", value=1)
    svc.step()
    assert svc.step().action == "idle"  # one Draft MR open in the only repository
    assert len(_tasks(env.db)) == 1

    monkeypatch.setattr("gtaf_factory.automation.report.spent_today", lambda db, now=None: 999.0)
    assert svc.step().action == "budget"


def test_the_failsafe_turns_automation_off_after_failures_in_a_row(env: Any) -> None:
    env.fake.tasks.update({"t3": task("t3", priority="3"), "t4": task("t4", priority="3")})
    switch.set_limit(env.db, actor=PERSON, name="failsafe_consecutive_failures", value=2)
    svc = env.make([WorkflowState.FAILED, WorkflowState.FAILED])
    svc.step()
    assert switch.is_on(env.db)
    svc.step()
    assert not switch.is_on(env.db)
    assert "fail-safe" in switch.sessions(env.db)[0].disabled_reason


def test_a_finished_dry_run_is_not_a_failure_and_goes_back_to_to_do(env: Any) -> None:
    env.fake.tasks.update({"t3": task("t3", priority="3"), "t4": task("t4", priority="3")})
    switch.set_limit(env.db, actor=PERSON, name="failsafe_consecutive_failures", value=2)
    dry = DriveOutcome(stop_reason="dry run (AUTOMATION_DRY_RUN): ...", dry_run_finished=True)
    svc = env.make([(WorkflowState.DESIGN_COMPLETE, dry)] * 3)

    for _ in range(3):
        assert svc.step().action == "dry_run"

    assert switch.is_on(env.db)  # three dry runs in a row are not three failures
    assert {t.state for t in _tasks(env.db)} == {"DRY_RUN"}
    assert env.fake.tasks["t1"]["status"]["status"] == "to do"
    comments = [r.content.decode() for r in env.fake.requests if r.method == "POST"]
    assert any("Dry run finished" in c for c in comments)


def test_a_dry_run_task_is_taken_again_once_a_person_moves_it_back(env: Any) -> None:
    dry = DriveOutcome(stop_reason="dry run", dry_run_finished=True)
    svc = env.make([(WorkflowState.DESIGN_COMPLETE, dry), WorkflowState.FAILED])
    svc.step()
    [t1] = _tasks(env.db)
    assert t1.state == "DRY_RUN"
    # A person moves it back to ready a couple of minutes later.
    env.clock["now"] = NOW + timedelta(minutes=2)
    env.fake.tasks["t1"]["status"]["status"] = "ready for ai"
    env.fake.tasks["t1"]["date_updated"] = str(int(env.clock["now"].timestamp() * 1000))
    env.fake.tasks.pop("t2", None)

    svc.step()

    assert [t.clickup_task_id for t in _tasks(env.db)] == ["t1", "t1"]


def test_a_task_that_cannot_become_a_workflow_fails_and_the_next_is_taken(env: Any) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW])
    calls = {"n": 0}
    real = svc.workflow_factory

    def flaky(db: Session, t: AutomationTask, request: Any) -> uuid.UUID:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ValueError("the description is empty")
        return real(db, t, request)

    svc.workflow_factory = flaky
    assert svc.step().action == "mr_ready"
    states = {t.clickup_task_id: t.state for t in _tasks(env.db)}
    assert states == {"t1": "FAILED", "t2": "MR_READY"}


def test_limits_default_from_settings() -> None:
    assert replace(defaults(), max_extra_iterations=1).max_extra_iterations == 1
    assert intake.STATUS_IN_PROGRESS[0] == "ai: in progress"


def _merged(outcome: str, **extra: Any):  # noqa: ANN202
    def sync(db: Session, ids: list[uuid.UUID]) -> list[Any]:
        return [
            SimpleNamespace(
                workflow_id=w,
                outcome=outcome,
                mr_url="https://gl/mr/7",
                revise_requested_by=extra.get("reviser"),
            )
            for w in ids
        ]

    return sync


def test_a_merged_mr_marks_the_task_done_and_a_closed_one_closed(env: Any) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.AWAITING_HUMAN_REVIEW])
    svc.step()
    svc.step()
    t1, t2 = _tasks(env.db)
    svc.mr_sync = lambda db, ids: [
        SimpleNamespace(
            workflow_id=t1.workflow_id, outcome="merged", mr_url="u", revise_requested_by=None
        ),
        SimpleNamespace(
            workflow_id=t2.workflow_id, outcome="closed", mr_url="u", revise_requested_by=None
        ),
    ]
    assert svc.follow_merge_requests(force=True) == 2
    assert {t.clickup_task_id: t.state for t in _tasks(env.db)} == {"t1": "DONE", "t2": "CLOSED"}
    assert env.fake.tasks["t1"]["status"]["status"] == "done"
    assert env.fake.tasks["t2"]["status"]["status"] == "closed"


def test_a_revise_note_starts_a_revision_round_and_the_task_runs_again(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.AWAITING_HUMAN_REVIEW])
    svc.step()
    [t1] = _tasks(env.db)
    started: list[tuple[Any, str, str]] = []

    def fake_request(db: Session, workflow_id: Any, *, requested_by: str, trigger: str, **_k: Any):
        started.append((workflow_id, requested_by, trigger))
        db.get(Workflow, workflow_id).current_state = WorkflowState.CHANGES_REQUIRED

    monkeypatch.setattr(
        "gtaf_factory.orchestrator.workflows.mr_revision.request_mr_revision", fake_request
    )
    svc.mr_sync = _merged("updated", reviser="dana.reviewer")
    assert svc.follow_merge_requests(force=True) == 1
    assert started == [(t1.workflow_id, "gitlab:dana.reviewer", "mr_note")]
    assert env.db.get(AutomationTask, t1.task_id).state == "RUNNING"
    # the next pass answers the review before taking a new task
    assert svc.step().task_id == t1.task_id


def test_no_revision_round_when_auto_revise_is_off(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW])
    svc.step()
    monkeypatch.setattr(
        "gtaf_factory.automation.service.app_settings.automation_auto_revise", False
    )
    svc.mr_sync = _merged("updated", reviser="dana.reviewer")
    assert svc.follow_merge_requests(force=True) == 0
    assert _tasks(env.db)[0].state == "MR_READY"


def test_an_open_mr_limit_of_zero_means_no_limit(env: Any) -> None:
    svc = env.make([WorkflowState.AWAITING_HUMAN_REVIEW, WorkflowState.AWAITING_HUMAN_REVIEW])
    switch.set_limit(env.db, actor=PERSON, name="max_open_mrs_per_repo", value=0)
    svc.step()
    assert svc.step().action != "idle"  # a Draft MR is open, and the next task is still taken
    assert len(_tasks(env.db)) == 2
