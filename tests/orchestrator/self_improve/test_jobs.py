"""The durable post-workflow evaluation queue: hook, enqueue, claim, retry, recovery.

DB tests: run with ``DATABASE_URL`` pointing at a throwaway database (never the dev database).
"""

from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session

from gtaf_factory.database import self_improve_hook as hooks
from gtaf_factory.database.models.self_improve_job import SelfImproveJob, SelfImproveJobStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.self_improve.config import SelfImproveSettings
from gtaf_factory.orchestrator.self_improve.worker import (
    JobContext,
    JobWorker,
    SkipJob,
    enqueue_evaluation,
    pending_jobs,
)

pytestmark = pytest.mark.filterwarnings("ignore::sqlalchemy.exc.SAWarning")


@pytest.fixture()
def conn() -> Generator:
    connection = engine.connect()
    transaction = connection.begin()
    try:
        yield connection
    finally:
        if transaction.is_active:
            transaction.rollback()
        connection.close()


@pytest.fixture()
def sessions(conn):
    """A session factory whose commits are savepoints inside the test's rolled-back transaction."""

    def factory() -> Session:
        return Session(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)

    return factory


def _settings(**overrides) -> SelfImproveSettings:
    values = {"self_improve_enabled": True, "self_improve_max_attempts": 2}
    values.update(overrides)
    return SelfImproveSettings(**values)


def _workflow(db: Session, state: WorkflowState = WorkflowState.REVIEW_PASSED) -> Workflow:
    wf = Workflow(name="self-improve job test", created_by="tests@example.invalid")
    db.add(wf)
    db.flush()
    wf.current_state = state
    db.commit()
    return wf


# ----- enqueue -------------------------------------------------------------------------------


def test_enqueue_creates_one_open_job_and_suppresses_duplicates(sessions) -> None:
    with sessions() as db:
        wf = _workflow(db)
        first = enqueue_evaluation(db, wf.workflow_id, trigger_state="AWAITING_HUMAN_REVIEW")
        second = enqueue_evaluation(db, wf.workflow_id, trigger_state="AWAITING_HUMAN_REVIEW")
        assert first is not None
        assert second is None
        assert [j.job_id for j in pending_jobs(db)] == [first.job_id]
        assert first.payload["trigger_state"] == "AWAITING_HUMAN_REVIEW"


def test_a_finished_job_does_not_block_a_new_one(sessions) -> None:
    with sessions() as db:
        wf = _workflow(db)
        first = enqueue_evaluation(db, wf.workflow_id)
        assert first is not None
        first.status = SelfImproveJobStatus.DONE.value
        db.commit()
        assert enqueue_evaluation(db, wf.workflow_id) is not None


# ----- hook ----------------------------------------------------------------------------------


def test_hook_collects_only_workflows_that_reached_a_finishing_state(sessions) -> None:
    with sessions() as db:
        done = _workflow(db, WorkflowState.REVIEW_PASSED)
        busy = _workflow(db, WorkflowState.ENGINEERING_RUNNING)
        done.current_state = WorkflowState.AWAITING_HUMAN_REVIEW
        busy.current_state = WorkflowState.CI_RUNNING
        hooks.collect(db)
        pending = db.info.get(hooks.PENDING_KEY)
        assert pending == {done.workflow_id: "AWAITING_HUMAN_REVIEW"}
        hooks.forget(db)


def test_hook_ignores_a_workflow_already_in_a_finishing_state(sessions) -> None:
    with sessions() as db:
        wf = _workflow(db, WorkflowState.FAILED)
        wf.name = "renamed"  # dirty, but the state did not change
        hooks.collect(db)
        assert not db.info.get(hooks.PENDING_KEY)


def test_hook_queue_writes_a_job_in_its_own_session(sessions, monkeypatch) -> None:
    import gtaf_factory.database.session as session_module

    monkeypatch.setattr(session_module, "SessionLocal", sessions)
    with sessions() as db:
        wf = _workflow(db)
        wf.current_state = WorkflowState.HUMAN_INTERVENTION_REQUIRED
        hooks.collect(db)
        hooks.queue(db)
        jobs = pending_jobs(db)
        assert [j.workflow_id for j in jobs] == [wf.workflow_id]
        assert jobs[0].payload["trigger_state"] == "HUMAN_INTERVENTION_REQUIRED"


def test_hook_errors_never_reach_the_workflow_commit(sessions, monkeypatch) -> None:
    import gtaf_factory.orchestrator.self_improve.worker as worker_module

    def boom(*_a, **_k):
        raise RuntimeError("database gone")

    monkeypatch.setattr(worker_module, "enqueue_evaluation", boom)
    with sessions() as db:
        wf = _workflow(db)
        db.info[hooks.PENDING_KEY] = {wf.workflow_id: "FAILED"}
        hooks.queue(db)  # must not raise
        assert hooks.PENDING_KEY not in db.info


def test_hook_is_not_installed_when_disabled(monkeypatch) -> None:
    monkeypatch.delenv(hooks.ENV_KILL_SWITCH, raising=False)
    monkeypatch.setenv("SELF_IMPROVE_ENABLED", "false")
    monkeypatch.setattr(hooks, "_installed", False)
    assert hooks.install_if_enabled() is False


def test_kill_switch_wins_over_the_setting(monkeypatch) -> None:
    monkeypatch.setenv(hooks.ENV_KILL_SWITCH, "1")
    monkeypatch.setenv("SELF_IMPROVE_ENABLED", "true")
    monkeypatch.setattr(hooks, "_installed", False)
    assert hooks.install_if_enabled() is False


# ----- worker --------------------------------------------------------------------------------


def test_worker_runs_a_job_and_records_the_result(sessions) -> None:
    seen: list[JobContext] = []
    result_id = uuid.uuid4()

    def handler(ctx: JobContext) -> uuid.UUID:
        seen.append(ctx)
        ctx.heartbeat()
        return result_id

    with sessions() as db:
        wf = _workflow(db)
        job = enqueue_evaluation(db, wf.workflow_id)
        assert job is not None
        job_id = job.job_id
    worker = JobWorker(sessions, handler, settings=_settings(), worker_id="test-worker")
    assert worker.run_one() is True
    assert worker.run_one() is False  # queue now empty
    with sessions() as db:
        done = db.get(SelfImproveJob, job_id)
        assert done is not None
        assert done.status == "DONE"
        assert done.result_artefact_id == result_id
        assert done.claimed_by is None
        assert done.finished_at is not None
    assert seen[0].workflow_id == wf.workflow_id


def test_a_failing_job_is_retried_then_marked_failed(sessions) -> None:
    def handler(ctx: JobContext) -> None:
        raise RuntimeError("judge unavailable")

    with sessions() as db:
        wf = _workflow(db)
        job = enqueue_evaluation(db, wf.workflow_id)
        assert job is not None
        job_id = job.job_id
    worker = JobWorker(sessions, handler, settings=_settings(self_improve_max_attempts=2))
    worker.run_one()
    with sessions() as db:
        row = db.get(SelfImproveJob, job_id)
        assert (
            row is not None and row.status == "QUEUED" and "judge unavailable" in (row.error or "")
        )
    worker.run_one()
    with sessions() as db:
        row = db.get(SelfImproveJob, job_id)
        assert row is not None and row.status == "FAILED" and row.attempts == 2


def test_skip_is_recorded_and_not_retried(sessions) -> None:
    def handler(ctx: JobContext) -> None:
        raise SkipJob("no change to judge")

    with sessions() as db:
        wf = _workflow(db)
        job = enqueue_evaluation(db, wf.workflow_id)
        assert job is not None
        job_id = job.job_id
    JobWorker(sessions, handler, settings=_settings()).run_one()
    with sessions() as db:
        row = db.get(SelfImproveJob, job_id)
        assert row is not None and row.status == "SKIPPED" and row.error == "no change to judge"


def test_stale_running_jobs_are_recovered(sessions) -> None:
    now = datetime.now(UTC)
    with sessions() as db:
        wf = _workflow(db)
        job = enqueue_evaluation(db, wf.workflow_id)
        assert job is not None
        job.status = "RUNNING"
        job.attempts = 1
        job.claimed_by = "dead-process"
        job.heartbeat_at = now - timedelta(hours=2)
        db.commit()
        job_id = job.job_id
    worker = JobWorker(
        sessions, lambda ctx: None, settings=_settings(self_improve_stale_after_s=900)
    )
    assert worker.recover_stale() == 1
    with sessions() as db:
        row = db.get(SelfImproveJob, job_id)
        assert row is not None and row.status == "QUEUED" and row.claimed_by is None


def test_release_mine_requeues_without_counting_the_try(sessions) -> None:
    with sessions() as db:
        wf = _workflow(db)
        job = enqueue_evaluation(db, wf.workflow_id)
        assert job is not None
        job_id = job.job_id
    worker = JobWorker(sessions, lambda ctx: None, settings=_settings(), worker_id="me")
    with sessions() as db:
        claimed = worker.claim_next(db)
        assert claimed is not None and claimed.attempts == 1
    assert worker.release_mine() == 1
    with sessions() as db:
        row = db.get(SelfImproveJob, job_id)
        assert row is not None and row.status == "QUEUED" and row.attempts == 0


def test_two_workers_never_claim_the_same_job() -> None:
    """Real commits on two connections (cleaned up afterwards): SKIP LOCKED keeps claims apart."""
    from gtaf_factory.database.session import SessionLocal

    with SessionLocal() as setup:
        wf = Workflow(name="skip-locked test", created_by="tests@example.invalid")
        setup.add(wf)
        setup.commit()
        workflow_id = wf.workflow_id
        job = enqueue_evaluation(setup, workflow_id)
        assert job is not None
    try:
        a = JobWorker(SessionLocal, lambda ctx: None, settings=_settings(), worker_id="a")
        b = JobWorker(SessionLocal, lambda ctx: None, settings=_settings(), worker_id="b")
        with SessionLocal() as holder:
            claimed = holder.scalar(
                SelfImproveJob.__table__.select()
                .where(SelfImproveJob.workflow_id == workflow_id)
                .with_for_update()
            )
            assert claimed is not None
            # While ``holder`` keeps the row locked, ``b`` skips it instead of waiting.
            with SessionLocal() as other:
                assert b.claim_next(other) is None
            holder.rollback()
        with SessionLocal() as db:
            got = a.claim_next(db)
            assert got is not None and got.claimed_by == "a"
        with SessionLocal() as db:
            assert b.claim_next(db) is None  # already RUNNING
    finally:
        with SessionLocal() as cleanup:
            cleanup.execute(delete(SelfImproveJob).where(SelfImproveJob.workflow_id == workflow_id))
            cleanup.execute(delete(Workflow).where(Workflow.workflow_id == workflow_id))
            cleanup.commit()


def test_hook_waits_for_the_outer_commit_not_a_savepoint(sessions, monkeypatch) -> None:
    """A savepoint release fires after_commit too; queueing there deadlocked a live workflow.

    The failure handler moves the workflow to FAILED inside a savepoint while holding its row
    lock. Queueing then made the job INSERT (on another connection) wait on that lock forever.
    """
    from sqlalchemy import event

    import gtaf_factory.database.session as session_module

    monkeypatch.setattr(session_module, "SessionLocal", sessions)
    with sessions() as db:
        wf = _workflow(db, WorkflowState.ENGINEERING_RUNNING)
        event.listen(db, "after_flush", hooks.collect)
        event.listen(db, "after_commit", hooks.queue)
        event.listen(db, "after_rollback", hooks.forget)
        with db.begin_nested():
            wf.current_state = WorkflowState.FAILED
        assert pending_jobs(db) == []
        assert db.info[hooks.PENDING_KEY] == {wf.workflow_id: "FAILED"}
        with db.begin_nested():  # a later stage that fails keeps what was collected
            db.flush()
            raise_and_roll_back = db.begin_nested()
            raise_and_roll_back.rollback()
        assert db.info[hooks.PENDING_KEY] == {wf.workflow_id: "FAILED"}
        db.commit()
        assert [j.workflow_id for j in pending_jobs(db)] == [wf.workflow_id]
        assert hooks.PENDING_KEY not in db.info
