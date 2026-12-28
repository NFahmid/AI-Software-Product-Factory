"""The durable queue of post-workflow evaluations and the thread that works it.

* ``enqueue_evaluation`` writes one ``self_improve_jobs`` row (at most one open job per workflow);
* ``JobWorker.run_one`` claims the oldest queued job with ``FOR UPDATE SKIP LOCKED`` (two CLI
  processes never take the same job), runs the handler and records the outcome;
* ``recover_stale`` puts back jobs whose worker stopped sending heartbeats (a crash, a killed CLI);
* ``Dispatcher`` runs a ``JobWorker`` on one daemon thread while the CLI is open. At exit, a job
  this process still holds goes back to the queue, so the next CLI start picks it up.

Nothing here raises into the caller's workflow: errors end up in the job row.
"""

from __future__ import annotations

import atexit
import os
import socket
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gtaf_factory.database.models.self_improve_job import (
    SelfImproveJob,
    SelfImproveJobKind,
    SelfImproveJobStatus,
)
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.self_improve.config import (
    SelfImproveSettings,
    load_self_improve_settings,
)

logger = get_logger("factory.self_improve")

OPEN_STATUSES = (SelfImproveJobStatus.QUEUED.value, SelfImproveJobStatus.RUNNING.value)
IDLE_POLL_SECONDS = 30.0


class SkipJob(Exception):  # noqa: N818 - reads as "skip job", like StopIteration
    """Raised by a handler when the job has nothing to do (recorded as SKIPPED, never retried)."""


@dataclass
class JobContext:
    """What a handler gets: the job's identity and a way to say it is still alive."""

    job_id: uuid.UUID
    workflow_id: uuid.UUID
    payload: dict[str, Any]
    deadline: datetime
    heartbeat: Callable[[], None]
    progress: Callable[[str], None] = field(default=lambda _msg: None)


#: Returns the artefact id of the result (an evaluation report), or None.
JobHandler = Callable[[JobContext], uuid.UUID | None]


def _now() -> datetime:
    return datetime.now(UTC)


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"[:120]


def enqueue_evaluation(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    trigger_state: str = "",
    requested_by: str = "hook",
    extra: dict[str, Any] | None = None,
) -> SelfImproveJob | None:
    """Queue an evaluation of ``workflow_id`` unless one is already queued or running.

    Commits. Returns the new job, or None when an open job already exists.
    """
    existing = db.scalar(
        select(SelfImproveJob).where(
            SelfImproveJob.workflow_id == workflow_id,
            SelfImproveJob.kind == SelfImproveJobKind.EVALUATE.value,
            SelfImproveJob.status.in_(OPEN_STATUSES),
        )
    )
    if existing is not None:
        return None
    job = SelfImproveJob(
        workflow_id=workflow_id,
        kind=SelfImproveJobKind.EVALUATE.value,
        status=SelfImproveJobStatus.QUEUED.value,
        attempts=0,
        payload={"trigger_state": trigger_state, "requested_by": requested_by, **(extra or {})},
    )
    db.add(job)
    try:
        db.commit()
    except IntegrityError:  # another process queued it between our check and our insert
        db.rollback()
        return None
    return job


def pending_jobs(db: Session) -> list[SelfImproveJob]:
    return list(
        db.scalars(
            select(SelfImproveJob)
            .where(SelfImproveJob.status.in_(OPEN_STATUSES))
            .order_by(SelfImproveJob.created_at)
        ).all()
    )


def recent_jobs(db: Session, limit: int = 20) -> list[SelfImproveJob]:
    return list(
        db.scalars(
            select(SelfImproveJob).order_by(SelfImproveJob.created_at.desc()).limit(limit)
        ).all()
    )


class JobWorker:
    """Claims and runs one job at a time. ``session_factory`` returns a new ``Session``."""

    def __init__(
        self,
        session_factory: Callable[[], AbstractContextManager[Session]],
        handler: JobHandler,
        *,
        settings: SelfImproveSettings | None = None,
        worker_id: str | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._sessions = session_factory
        self._handler = handler
        self._settings = settings or load_self_improve_settings()
        self.worker_id = worker_id or default_worker_id()
        self._clock = clock
        self.current_job_id: uuid.UUID | None = None

    # -- queue maintenance --

    def recover_stale(self) -> int:
        """Re-queue RUNNING jobs whose heartbeat is older than the stale limit. Returns the count."""
        cutoff = self._clock() - timedelta(seconds=self._settings.self_improve_stale_after_s)
        recovered = 0
        with self._sessions() as db:
            rows = db.scalars(
                select(SelfImproveJob)
                .where(
                    SelfImproveJob.status == SelfImproveJobStatus.RUNNING.value,
                    SelfImproveJob.heartbeat_at < cutoff,
                )
                .with_for_update(skip_locked=True)
            ).all()
            for job in rows:
                if job.attempts >= self._settings.self_improve_max_attempts:
                    job.status = SelfImproveJobStatus.FAILED.value
                    job.error = (job.error or "") + "\nWorker stopped responding (no heartbeat)."
                    job.finished_at = self._clock()
                else:
                    job.status = SelfImproveJobStatus.QUEUED.value
                job.claimed_by = None
                recovered += 1
            db.commit()
        return recovered

    def release_mine(self) -> int:
        """Put back jobs this worker still holds (called at exit). Returns the count."""
        with self._sessions() as db:
            result = db.execute(
                update(SelfImproveJob)
                .where(
                    SelfImproveJob.status == SelfImproveJobStatus.RUNNING.value,
                    SelfImproveJob.claimed_by == self.worker_id,
                )
                # Closing the CLI is not the job's fault: the interrupted try does not count.
                .values(
                    status=SelfImproveJobStatus.QUEUED.value,
                    claimed_by=None,
                    attempts=SelfImproveJob.attempts - 1,
                )
            )
            db.commit()
            return int(getattr(result, "rowcount", 0) or 0)

    # -- running --

    def claim_next(self, db: Session) -> SelfImproveJob | None:
        job = db.scalar(
            select(SelfImproveJob)
            .where(SelfImproveJob.status == SelfImproveJobStatus.QUEUED.value)
            .order_by(SelfImproveJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if job is None:
            db.rollback()
            return None
        job.status = SelfImproveJobStatus.RUNNING.value
        job.claimed_by = self.worker_id
        job.heartbeat_at = self._clock()
        job.attempts = (job.attempts or 0) + 1
        db.commit()
        return job

    def run_one(self, *, progress: Callable[[str], None] | None = None) -> bool:
        """Claim and run the next job. Returns False when the queue was empty."""
        with self._sessions() as db:
            job = self.claim_next(db)
            if job is None:
                return False
            job_id, workflow_id = job.job_id, job.workflow_id
            payload = dict(job.payload or {})
            attempts = job.attempts
        self.current_job_id = job_id
        return self._run(job_id, workflow_id, payload, attempts, progress)

    def run_job(self, job_id: uuid.UUID, *, progress: Callable[[str], None] | None = None) -> bool:
        """Claim one specific queued job (the foreground ``/evaluate run``). False if not queued."""
        with self._sessions() as db:
            job = db.scalar(
                select(SelfImproveJob)
                .where(
                    SelfImproveJob.job_id == job_id,
                    SelfImproveJob.status == SelfImproveJobStatus.QUEUED.value,
                )
                .with_for_update(skip_locked=True)
            )
            if job is None:
                db.rollback()
                return False
            job.status = SelfImproveJobStatus.RUNNING.value
            job.claimed_by = self.worker_id
            job.heartbeat_at = self._clock()
            job.attempts = (job.attempts or 0) + 1
            db.commit()
            workflow_id, payload, attempts = job.workflow_id, dict(job.payload or {}), job.attempts
        self.current_job_id = job_id
        return self._run(job_id, workflow_id, payload, attempts, progress)

    def _run(
        self,
        job_id: uuid.UUID,
        workflow_id: uuid.UUID,
        payload: dict[str, Any],
        attempts: int,
        progress: Callable[[str], None] | None,
    ) -> bool:
        ctx = JobContext(
            job_id=job_id,
            workflow_id=workflow_id,
            payload=payload,
            deadline=self._clock() + timedelta(seconds=self._settings.self_improve_job_timeout_s),
            heartbeat=lambda: self._heartbeat(job_id),
            progress=progress or (lambda _msg: None),
        )
        status = SelfImproveJobStatus.DONE.value
        error: str | None = None
        result: uuid.UUID | None = None
        try:
            result = self._handler(ctx)
        except SkipJob as exc:
            status, error = SelfImproveJobStatus.SKIPPED.value, str(exc)[:2000]
        except Exception as exc:  # noqa: BLE001 - recorded on the job, never raised
            logger.warning("Self-improvement job %s failed: %s", str(job_id)[:8], exc)
            error = f"{type(exc).__name__}: {exc}"[:2000]
            retry = attempts < self._settings.self_improve_max_attempts
            status = (
                SelfImproveJobStatus.QUEUED.value if retry else SelfImproveJobStatus.FAILED.value
            )
        finally:
            self.current_job_id = None
        with self._sessions() as db:
            job = db.get(SelfImproveJob, job_id)
            if job is not None:
                job.status = status
                job.error = error
                job.claimed_by = None
                job.result_artefact_id = result
                if status != SelfImproveJobStatus.QUEUED.value:
                    job.finished_at = self._clock()
                db.commit()
        return True

    def _heartbeat(self, job_id: uuid.UUID) -> None:
        try:
            with self._sessions() as db:
                db.execute(
                    update(SelfImproveJob)
                    .where(SelfImproveJob.job_id == job_id)
                    .values(heartbeat_at=self._clock())
                )
                db.commit()
        except Exception:  # noqa: BLE001 - a missed heartbeat only risks a later re-queue
            pass


class Dispatcher:
    """Runs a ``JobWorker`` on one daemon thread; ``wake`` makes it look at the queue now."""

    def __init__(self, worker: JobWorker, *, idle_poll: float = IDLE_POLL_SECONDS) -> None:
        self.worker = worker
        self._idle_poll = idle_poll
        self._cond = threading.Condition()
        self._woken = False
        self._stop = False
        self._thread: threading.Thread | None = None
        self.busy = False

    def start(self) -> None:
        with self._cond:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(
                target=self._loop, name="self-improve-jobs", daemon=True
            )
            self._thread.start()

    def wake(self) -> None:
        with self._cond:
            self._woken = True
            self._cond.notify_all()

    def stop(self) -> None:
        with self._cond:
            self._stop = True
            self._cond.notify_all()

    def _loop(self) -> None:
        try:
            self.worker.recover_stale()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not recover stale self-improvement jobs: %s", exc)
        while True:
            with self._cond:
                if self._stop:
                    return
            ran = False
            try:
                self.busy = True
                ran = self.worker.run_one()
            except Exception as exc:  # noqa: BLE001 - e.g. the database is down; try later
                logger.warning("Self-improvement worker error: %s", exc)
            finally:
                self.busy = False
            if ran:
                continue
            with self._cond:
                if not self._woken and not self._stop:
                    self._cond.wait(self._idle_poll)
                self._woken = False


_dispatcher: Dispatcher | None = None
_dispatcher_lock = threading.Lock()


def default_handler(ctx: JobContext) -> uuid.UUID | None:
    from gtaf_factory.orchestrator.self_improve.pipeline import run_evaluation_job

    return run_evaluation_job(ctx)


def get_dispatcher() -> Dispatcher | None:
    return _dispatcher


def start_background_worker(
    session_factory: Callable[[], AbstractContextManager[Session]] | None = None,
    handler: JobHandler | None = None,
) -> Dispatcher | None:
    """Start the background thread once per process (the CLI calls this when it opens).

    Returns None (and starts nothing) when self-improvement or background running is off.
    """
    global _dispatcher
    settings = load_self_improve_settings()
    if not settings.self_improve_enabled or not settings.self_improve_background:
        return None
    with _dispatcher_lock:
        if _dispatcher is None:
            if session_factory is None:
                from gtaf_factory.database.session import SessionLocal

                session_factory = SessionLocal
            worker = JobWorker(session_factory, handler or default_handler, settings=settings)
            _dispatcher = Dispatcher(worker)
            atexit.register(_release_at_exit)
        _dispatcher.start()
        return _dispatcher


def _release_at_exit() -> None:
    if _dispatcher is None:
        return
    try:
        _dispatcher.stop()
        _dispatcher.worker.release_mine()
    except Exception:  # noqa: BLE001
        pass
