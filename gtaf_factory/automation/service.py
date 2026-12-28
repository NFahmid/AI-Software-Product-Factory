"""The automation service: one loop that takes ClickUp backlog tasks one by one and drives each.

``factory automation serve`` runs it (the systemd unit ``gtaf-factory-automation`` starts that). It
always runs; while the switch in the main menu is off it only writes its heartbeat. Each pass
(``AutomationService.step``) does at most one piece of work, in this order:

1. take over tasks of an earlier automation session, and tasks whose service died (stale lease);
2. go on with a task that is RUNNING but nobody drives (after a restart, or after a person
   resolved something by hand);
3. retry a task that paused on a temporary failure, once its time has come;
4. unless today's budget or task count is used up, take the next ready task from the enabled
   repositories' backlog lists (one open task per repository, a cap on open Draft MRs).

A task is driven with the same loop a person uses (``gtaf_factory.cli.driver.WorkflowDriver``), on a
non-interactive context whose decider is ``AutomationDecider``. Afterwards the task is settled from
the workflow's state: a Draft MR (MR_READY), a temporary pause (WAITING_RETRY), or FAILED with the
reason, reported on the ClickUp task. A run of failed tasks turns automation off (fail-safe).
"""

from __future__ import annotations

import io
import os
import signal
import socket
import threading
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gtaf_factory.automation import intake, report, switch
from gtaf_factory.automation.authority import AutomationAuthority
from gtaf_factory.automation.decider import AutomationDecider, Decision
from gtaf_factory.automation.limits import AutomationLimits, retry_delay
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.automation import (
    OPEN_TASK_STATES,
    AutomationSession,
    AutomationTask,
    AutomationTaskState,
)
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger("gtaf.automation.service")

SessionFactory = Callable[[], AbstractContextManager[Session]]
#: A task whose driver has not written a heartbeat for this long is taken over.
STALE_LEASE = timedelta(minutes=10)
HEARTBEAT_SECONDS = 30.0

MR_STATES = {
    WorkflowState.DRAFT_MR_CREATED,
    WorkflowState.AWAITING_HUMAN_REVIEW,
}
ENDED_STATES = {
    WorkflowState.FAILED,
    WorkflowState.CANCELLED,
    WorkflowState.PRODUCT_REJECTED,
    WorkflowState.MR_CLOSED,
}


@dataclass
class StepResult:
    """What one pass did (for logs and tests)."""

    action: str
    task_id: uuid.UUID | None = None
    detail: str = ""


@dataclass
class DriveOutcome:
    """What driving a workflow left behind (the decider's view of it)."""

    decisions: list[Decision] = field(default_factory=list)
    stop_reason: str | None = None
    paused: bool = False
    error: str | None = None
    #: A dry run reached the push (the planned end of a dry run, not a failure).
    dry_run_finished: bool = False


#: Drives one workflow: ``(task, authority, limits, task_ref, should_stop) -> DriveOutcome``.
Driver = Callable[
    [AutomationTask, AutomationAuthority, AutomationLimits, dict, Callable[[], bool]], DriveOutcome
]


class AutomationService:
    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        runner_id: str,
        driver: Driver | None = None,
        client_factory: Callable[[Session], Any] | None = None,
        workflow_factory: Callable[[Session, AutomationTask, intake.PreparedRequest], uuid.UUID]
        | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        dry_run: bool | None = None,
        mr_sync: Callable[[Session, list[uuid.UUID]], list[Any]] | None = None,
        mr_sync_seconds: float | None = None,
    ) -> None:
        self.session = session_factory
        self.runner_id = runner_id
        self.driver = driver or default_driver(dry_run=dry_run)
        self.client_factory = client_factory or intake.open_client
        self.workflow_factory = workflow_factory or create_workflow
        self.clock = clock
        self.stop_event = threading.Event()
        self.mr_sync = mr_sync or sync_merge_requests
        self.mr_sync_seconds = float(
            mr_sync_seconds
            if mr_sync_seconds is not None
            else max(300, int(app_settings.mr_sync_interval_seconds or 0))
        )
        self._last_mr_sync: datetime | None = None

    # ----- one pass ---------------------------------------------------------------------------

    def step(self) -> StepResult:
        now = self.clock()
        with self.session() as db:
            session = switch.active_session(db)
            if session is None:
                switch.heartbeat(
                    db, runner_id=self.runner_id, status="idle: full automation is off"
                )
                db.commit()
                return StepResult("off")
            self._adopt(db, session, now)
            db.commit()
            session_id, person = session.session_id, session.enabled_by
            limits = switch.current_limits(db)
        self.follow_merge_requests(now)

        task_id = self._next_open_task(now)
        if task_id is not None:
            return self._run(task_id, session_id, person, limits)
        with self.session() as db:
            blocked = report.budget_block(db, limits, now)
            if blocked:
                switch.heartbeat(db, runner_id=self.runner_id, status=f"waiting: {blocked}")
                db.commit()
                return StepResult("budget", detail=blocked)
        taken = self._take_next(session_id, limits)
        if taken is None:
            with self.session() as db:
                switch.heartbeat(db, runner_id=self.runner_id, status="idle: no ready task")
                db.commit()
            return StepResult("idle")
        return self._run(taken, session_id, person, limits)

    # ----- housekeeping -----------------------------------------------------------------------

    def _adopt(self, db: Session, session: AutomationSession, now: datetime) -> None:
        """Open tasks of an ended session move to this one; dead leases are released."""
        for task in db.scalars(
            select(AutomationTask).where(
                AutomationTask.state.in_(OPEN_TASK_STATES),
                AutomationTask.session_id != session.session_id,
            )
        ):
            task.session_id = session.session_id
        for task in db.scalars(
            select(AutomationTask).where(
                AutomationTask.state.in_(OPEN_TASK_STATES),
                AutomationTask.claimed_by.is_not(None),
            )
        ):
            beat = task.heartbeat_at
            if beat is None or now - beat > STALE_LEASE:
                logger.warning("taking over task %s from %s", task.task_id, task.claimed_by)
                task.claimed_by = None
        for task in db.scalars(
            select(AutomationTask).where(
                AutomationTask.state == AutomationTaskState.QUEUED.value,
                AutomationTask.workflow_id.is_(None),
                AutomationTask.claimed_by.is_(None),
            )
        ):
            # The service stopped between taking the task and creating its workflow.
            task.state = AutomationTaskState.FAILED.value
            task.last_error = "interrupted before its workflow was created; move it to ready again"
            task.finished_at = now
        db.flush()

    def _next_open_task(self, now: datetime) -> uuid.UUID | None:
        """A RUNNING task nobody drives, else a WAITING_RETRY task that is due (oldest first)."""
        with self.session() as db:
            running = db.scalars(
                select(AutomationTask.task_id)
                .where(
                    AutomationTask.state.in_(
                        (AutomationTaskState.RUNNING.value, AutomationTaskState.QUEUED.value)
                    ),
                    AutomationTask.claimed_by.is_(None),
                    AutomationTask.workflow_id.is_not(None),
                )
                .order_by(AutomationTask.created_at)
                .limit(1)
            ).first()
            if running is not None:
                return running
            return db.scalars(
                select(AutomationTask.task_id)
                .where(
                    AutomationTask.state == AutomationTaskState.WAITING_RETRY.value,
                    AutomationTask.claimed_by.is_(None),
                    AutomationTask.retry_at <= now,
                )
                .order_by(AutomationTask.retry_at)
                .limit(1)
            ).first()

    # ----- taking a new task ------------------------------------------------------------------

    def _take_next(self, session_id: uuid.UUID, limits: AutomationLimits) -> uuid.UUID | None:
        with self.session() as db:
            repos = switch.ready_repos(db)
            if not repos:
                return None
            open_by_repo = {
                repo
                for repo in db.scalars(
                    select(AutomationTask.repo_connection_id).where(
                        AutomationTask.state.in_(OPEN_TASK_STATES)
                    )
                )
            }
            mrs = report.open_mrs(db)
            try:
                client = self.client_factory(db)
            except Exception as exc:  # noqa: BLE001 - ClickUp down or not configured
                switch.heartbeat(db, runner_id=self.runner_id, status=f"ClickUp: {exc}"[:255])
                db.commit()
                return None
            try:
                for repo in repos:
                    if repo.connection_id in open_by_repo:
                        continue
                    cap = limits.max_open_mrs_per_repo  # 0: no limit
                    if cap and mrs.get(repo.connection_id, 0) >= cap:
                        continue
                    try:
                        ready = intake.ready_tasks(db, client, str(repo.backlog_list_id))
                    except Exception as exc:  # noqa: BLE001 - one list failing skips that repo
                        logger.warning("backlog of %s could not be read: %s", repo.label, exc)
                        continue
                    for found in ready:
                        task_id = self._claim_new(db, client, session_id, repo, found)
                        if task_id is not None:
                            return task_id
            finally:
                close = getattr(client, "close", None)
                if callable(close):
                    close()
        return None

    def _claim_new(
        self,
        db: Session,
        client: Any,
        session_id: uuid.UUID,
        repo: switch.AutomationRepo,
        found: intake.BacklogTask,
    ) -> uuid.UUID | None:
        """Record the task as taken, tell ClickUp, create its workflow. None: someone else took it,
        or it could not be turned into a workflow (then it is FAILED and the next one is tried)."""
        task = AutomationTask(
            clickup_task_id=found.task_id,
            clickup_list_id=found.list_id,
            title=found.title[:500],
            url=found.url,
            repo_connection_id=repo.connection_id,
            session_id=session_id,
            state=AutomationTaskState.QUEUED.value,
            claimed_by=self.runner_id,
            heartbeat_at=self.clock(),
        )
        db.add(task)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return None
        intake.report(
            client,
            found.task_id,
            found.list_id,
            statuses=intake.STATUS_IN_PROGRESS,
            comment="The AI Product Factory took this task and is working on it (full automation).",
        )
        try:
            request = intake.prepare_request(client, found)
            workflow_id = self.workflow_factory(db, task, request)
        except Exception as exc:  # noqa: BLE001 - the task fails, the service goes on
            task.state = AutomationTaskState.FAILED.value
            task.last_error = f"could not create the workflow: {exc}"[:2000]
            task.claimed_by = None
            task.finished_at = self.clock()
            db.commit()
            intake.report(
                client,
                found.task_id,
                found.list_id,
                statuses=intake.STATUS_FAILED,
                comment=f"The factory could not start this task: {exc}",
            )
            return None
        task.workflow_id = workflow_id
        task.state = AutomationTaskState.RUNNING.value
        task.claimed_by = None  # ``_run`` claims it properly
        if request.skipped:
            task.last_error = "files not used: " + "; ".join(request.skipped)[:1900]
        db.commit()
        return task.task_id

    # ----- driving and settling ---------------------------------------------------------------

    def _claim(self, task_id: uuid.UUID) -> AutomationTask | None:
        with self.session() as db:
            task = db.execute(
                select(AutomationTask)
                .where(AutomationTask.task_id == task_id, AutomationTask.claimed_by.is_(None))
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if task is None:
                return None
            task.claimed_by = self.runner_id
            task.heartbeat_at = self.clock()
            task.state = AutomationTaskState.RUNNING.value
            db.commit()
            db.refresh(task)
            db.expunge(task)
            return task

    def _run(
        self, task_id: uuid.UUID, session_id: uuid.UUID, person: str, limits: AutomationLimits
    ) -> StepResult:
        task = self._claim(task_id)
        if task is None:
            return StepResult("skipped", task_id, "taken by another service")
        with self.session() as db:
            switch.heartbeat(db, runner_id=self.runner_id, status=f"running: {task.title[:120]}")
            db.commit()
        authority = AutomationAuthority(
            session_id=session_id, on_behalf_of=person, runner_id=self.runner_id
        )
        ref = {"id": task.clickup_task_id, "url": task.url, "title": task.title}
        beat = _Heartbeat(self.session, task_id, self.runner_id, self.clock)
        beat.start()
        try:
            outcome = self.driver(task, authority, limits, ref, self._should_stop)
        except Exception as exc:  # noqa: BLE001 - recorded on the task, the service goes on
            logger.exception("driving task %s failed", task_id)
            outcome = DriveOutcome(error=f"{type(exc).__name__}: {exc}")
        finally:
            beat.stop()
        return self._settle(task_id, outcome, limits)

    def _should_stop(self) -> bool:
        if self.stop_event.is_set():
            return True
        try:
            with self.session() as db:
                return not switch.is_on(db)
        except Exception:  # noqa: BLE001 - a database blip is not a reason to stop
            return False

    def _settle(
        self, task_id: uuid.UUID, outcome: DriveOutcome, limits: AutomationLimits
    ) -> StepResult:
        now = self.clock()
        with self.session() as db:
            task = db.get(AutomationTask, task_id)
            assert task is not None
            workflow = db.get(Workflow, task.workflow_id) if task.workflow_id else None
            state = workflow.current_state if workflow is not None else None
            task.claimed_by = None
            task.heartbeat_at = now
            on = switch.is_on(db)
            statuses: tuple[str, ...] | None
            if state in MR_STATES or state is WorkflowState.MR_MERGED:
                task.state = (
                    AutomationTaskState.DONE.value
                    if state is WorkflowState.MR_MERGED
                    else AutomationTaskState.MR_READY.value
                )
                task.finished_at = now
                statuses = intake.STATUS_MR_READY
                comment = mr_comment(db, task, outcome)
            elif outcome.dry_run_finished:
                # The planned end of a dry run: not a failure for the fail-safe, and taken again
                # (for real) once a person moves the task back to ready.
                task.state = AutomationTaskState.DRY_RUN.value
                task.finished_at = now
                task.last_error = outcome.stop_reason
                statuses = intake.STATUS_DRY_RUN_DONE
                comment = dry_run_comment(db, task, outcome)
            elif state in ENDED_STATES:
                task.state = AutomationTaskState.FAILED.value
                task.finished_at = now
                task.last_error = (outcome.stop_reason or outcome.error or state.value)[:2000]
                statuses = intake.STATUS_FAILED
                comment = failure_comment(db, task, outcome, state)
            elif outcome.paused and task.retries < limits.max_transient_retries:
                task.retries += 1
                task.state = AutomationTaskState.WAITING_RETRY.value
                task.retry_at = now + timedelta(seconds=retry_delay(task.retries))
                task.last_error = (outcome.stop_reason or "paused on a temporary problem")[:2000]
                statuses = None
                comment = (
                    f"Paused on a temporary problem ({task.last_error}). The factory tries again "
                    f"at {task.retry_at:%H:%M} UTC (retry {task.retries} of "
                    f"{limits.max_transient_retries})."
                )
            elif not on or self.stop_event.is_set():
                # Switched off or stopping: leave it to be picked up again later, unchanged.
                task.state = AutomationTaskState.RUNNING.value
                task.last_error = "stopped: full automation was turned off or the service stopped"
                statuses, comment = None, None
            else:
                task.state = AutomationTaskState.FAILED.value
                task.finished_at = now
                state_name = state.value if state is not None else "no workflow"
                task.last_error = (
                    outcome.stop_reason or outcome.error or f"stopped at {state_name}"
                )[:2000]
                statuses = intake.STATUS_FAILED
                comment = failure_comment(db, task, outcome, state)
            db.commit()
            settled = task.state
            clickup_task, clickup_list = task.clickup_task_id, task.clickup_list_id
            self._failsafe(db, limits)
        if statuses or comment:
            self._report(clickup_task, clickup_list, statuses, comment)
        return StepResult(settled.lower(), task_id, outcome.stop_reason or outcome.error or "")

    def _report(
        self,
        task_id: str,
        list_id: str | None,
        statuses: tuple[str, ...] | None,
        comment: str | None,
    ) -> None:
        if not list_id:
            return
        try:
            with self.session() as db:
                client = self.client_factory(db)
            try:
                intake.report(client, task_id, list_id, statuses=statuses, comment=comment)
            finally:
                close = getattr(client, "close", None)
                if callable(close):
                    close()
        except Exception as exc:  # noqa: BLE001 - ClickUp being down never changes the outcome
            logger.warning("ClickUp task %s could not be told: %s", task_id, exc)

    def _failsafe(self, db: Session, limits: AutomationLimits) -> None:
        """``failsafe_consecutive_failures`` failed tasks in a row turn automation off."""
        n = int(limits.failsafe_consecutive_failures)
        last = list(
            db.scalars(
                select(AutomationTask.state)
                .where(AutomationTask.finished_at.is_not(None))
                .order_by(AutomationTask.finished_at.desc())
                .limit(n)
            )
        )
        if len(last) == n and all(s == AutomationTaskState.FAILED.value for s in last):
            if switch.disable(
                db,
                actor=f"automation:{self.runner_id}",
                reason=f"fail-safe: {n} tasks in a row failed",
            ):
                logger.warning("full automation turned off by the fail-safe (%s failures)", n)
            db.commit()

    # ----- after the Draft MR -------------------------------------------------------------------

    def follow_merge_requests(self, now: datetime | None = None, *, force: bool = False) -> int:
        """Read GitLab for the automated Draft MRs (at most every ``mr_sync_seconds``): a merged
        MR closes the task as done, a closed one as closed, and a reviewer's ``/factory revise``
        note starts a revision round (``AUTOMATION_AUTO_REVISE``). Returns the tasks changed."""
        now = now or self.clock()
        if (
            not force
            and self._last_mr_sync is not None
            and (now - self._last_mr_sync).total_seconds() < self.mr_sync_seconds
        ):
            return 0
        self._last_mr_sync = now
        with self.session() as db:
            rows = list(
                db.scalars(
                    select(AutomationTask).where(
                        AutomationTask.state == AutomationTaskState.MR_READY.value,
                        AutomationTask.workflow_id.is_not(None),
                    )
                )
            )
            if not rows:
                return 0
            by_workflow = {t.workflow_id: t.task_id for t in rows if t.workflow_id is not None}
            try:
                results = self.mr_sync(db, list(by_workflow))
            except Exception as exc:  # noqa: BLE001 - GitLab down: try again next time
                logger.warning("MR sync failed: %s", exc)
                return 0
        changed = 0
        for result in results:
            task_id = by_workflow.get(result.workflow_id)
            if task_id is not None and self._after_mr_sync(task_id, result, now):
                changed += 1
        return changed

    def _after_mr_sync(self, task_id: uuid.UUID, result: Any, now: datetime) -> bool:
        outcome = str(getattr(result, "outcome", ""))
        reviser = getattr(result, "revise_requested_by", None)
        statuses: tuple[str, ...] | None = None
        comment: str | None = None
        with self.session() as db:
            task = db.get(AutomationTask, task_id)
            if task is None or task.state != AutomationTaskState.MR_READY.value:
                return False
            if outcome == "merged":
                task.state = AutomationTaskState.DONE.value
                task.finished_at = now
                statuses = intake.STATUS_DONE
                comment = f"The merge request was merged: {result.mr_url or ''}".strip()
            elif outcome == "closed":
                task.state = AutomationTaskState.CLOSED.value
                task.finished_at = now
                statuses = intake.STATUS_CLOSED
                comment = "The merge request was closed without merging."
            elif reviser and app_settings.automation_auto_revise and switch.is_on(db):
                problem = self._start_revision(db, task, str(reviser))
                if problem is None:
                    task.state = AutomationTaskState.RUNNING.value
                    task.finished_at = None
                    task.claimed_by = None
                    statuses = intake.STATUS_IN_PROGRESS
                    comment = (
                        f"{reviser} asked for changes on the MR (/factory revise): the factory is "
                        "answering the review comments."
                    )
                else:
                    comment = f"{reviser} asked for changes, but the factory cannot: {problem}"
            else:
                return False
            db.commit()
            clickup_task, clickup_list = task.clickup_task_id, task.clickup_list_id
        self._report(clickup_task, clickup_list, statuses, comment)
        return True

    @staticmethod
    def _start_revision(db: Session, task: AutomationTask, reviser: str) -> str | None:
        """The reviewer's note is the request (GitLab says who wrote it and that they are a
        Developer or above); the round is capped by ``MR_REVISION_MAX_ROUNDS``."""
        from gtaf_factory.orchestrator.workflows.mr_revision import request_mr_revision

        try:
            request_mr_revision(
                db,
                task.workflow_id,  # type: ignore[arg-type]
                requested_by=f"gitlab:{reviser}",
                trigger="mr_note",
                comment="Requested with /factory revise on the MR; started by full automation.",
            )
            db.flush()
        except Exception as exc:  # noqa: BLE001 - said on the ClickUp task, nothing changes
            db.rollback()
            return str(exc)
        return None

    # ----- the long-running loop --------------------------------------------------------------

    def serve(self, *, once: bool = False, poll_seconds: float | None = None) -> int:
        wait = float(poll_seconds or app_settings.automation_poll_seconds or 60)
        while not self.stop_event.is_set():
            try:
                result = self.step()
                logger.info(
                    "automation step: %s %s %s", result.action, result.task_id or "", result.detail
                )
            except Exception:  # noqa: BLE001 - the service must not die on one bad pass
                logger.exception("automation step failed")
                result = StepResult("error")
            if once:
                break
            # Straight on after real work; otherwise wait (interruptibly).
            if result.action in ("off", "idle", "budget", "error", "skipped"):
                self.stop_event.wait(wait)
        return 0


class _Heartbeat:
    """Keeps a task's lease (and the service's heartbeat) fresh while its workflow runs."""

    def __init__(
        self,
        session_factory: SessionFactory,
        task_id: uuid.UUID,
        runner_id: str,
        clock: Callable[[], datetime],
    ) -> None:
        self._session = session_factory
        self._task_id = task_id
        self._runner = runner_id
        self._clock = clock
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="automation-heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.wait(HEARTBEAT_SECONDS):
            try:
                with self._session() as db:
                    task = db.get(AutomationTask, self._task_id)
                    if task is not None and task.claimed_by == self._runner:
                        task.heartbeat_at = self._clock()
                    row = switch.state(db)
                    row.runner_heartbeat_at = self._clock()
                    db.commit()
            except Exception:  # noqa: BLE001 - the next beat tries again
                logger.warning("automation heartbeat failed")


# ----- the real collaborators ---------------------------------------------------------------------


def create_workflow(
    db: Session, task: AutomationTask, request: intake.PreparedRequest
) -> uuid.UUID:
    """The workflow for a backlog task, on the task's repository, with its files."""
    from gtaf_factory.orchestrator.workflows.service import WorkflowService

    service = WorkflowService(db)
    workflow = service.create_workflow(
        title=request.title or task.title[:200],
        description=request.description,
        source="clickup",
        context=f"ClickUp task {task.clickup_task_id} {task.url or ''}".strip(),
        created_by=f"automation (ClickUp task {task.clickup_task_id})",
        repo_connection_id=task.repo_connection_id,
        attachments=request.attachments,
    )
    service.commit()
    return workflow.workflow_id


def build_automation_context(
    authority: AutomationAuthority,
    decider: AutomationDecider,
    should_stop: Callable[[], bool],
    *,
    dry_run: bool,
) -> Any:
    """A non-interactive CLI context for one automated workflow: plain output to the service's
    log, no terminal to ask (any stray prompt ends as "not now"), the automation decider."""
    from dataclasses import replace

    from gtaf_factory.cli.bootstrap import build_context
    from gtaf_factory.cli.identity import ActorResolution
    from gtaf_factory.cli.settings import CliOptions

    options = CliOptions(actor=authority.on_behalf_of, plain=True, allow_push=not dry_run)
    ctx = build_context(options, stdin=io.StringIO(""))
    ctx.actor = ActorResolution(actor_id=authority.actor_id, source="automation")
    ctx.gate_decider = decider
    ctx.stop_requested = should_stop
    ctx.design_approval = True
    ctx.options = replace(ctx.options, allow_push=not dry_run)
    return ctx


def default_driver(*, dry_run: bool | None = None) -> Driver:
    dry = app_settings.automation_dry_run if dry_run is None else dry_run

    def drive(
        task: AutomationTask,
        authority: AutomationAuthority,
        limits: AutomationLimits,
        ref: dict,
        should_stop: Callable[[], bool],
    ) -> DriveOutcome:
        from gtaf_factory.cli.driver import WorkflowDriver
        from gtaf_factory.orchestrator.workflows.drive_lease import lease_is_held

        assert task.workflow_id is not None
        decider = AutomationDecider(authority=authority, limits=limits, task_ref=ref, dry_run=dry)
        ctx = build_automation_context(authority, decider, should_stop, dry_run=dry)
        if lease_is_held(ctx.session, task.workflow_id):
            return DriveOutcome(
                stop_reason="a person has this workflow open; tried again later", paused=True
            )
        WorkflowDriver(ctx).drive(task.workflow_id)
        return DriveOutcome(
            decisions=list(decider.decisions),
            stop_reason=decider.stop_reason,
            paused=decider.paused,
            dry_run_finished=decider.dry_run_finished,
        )

    return drive


def sync_merge_requests(db: Session, workflow_ids: list[uuid.UUID]) -> list[Any]:
    """The same read-only GitLab sync the menu and the API use, for these workflows."""
    from gtaf_factory.orchestrator.merge_request.gitlab_factory import gitlab_provider
    from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService

    results = MrLifecycleService(db, gitlab_provider(db)).sync_all(workflow_ids)
    db.commit()
    return results


# ----- what the ClickUp task is told -----------------------------------------------------------


def _decisions_text(outcome: DriveOutcome) -> str:
    if not outcome.decisions:
        return "No decision was needed."
    return "\n".join(f"- {d.gate}: {d.decision}, {d.summary}" for d in outcome.decisions)


def _cost(db: Session, workflow_id: uuid.UUID | None) -> str:
    if workflow_id is None:
        return "unknown"
    from gtaf_factory.orchestrator.costs import CostSummaryService

    try:
        return f"${float(CostSummaryService(db).for_workflow(workflow_id).total_cost_usd):.2f}"
    except Exception:  # noqa: BLE001
        return "unknown"


def mr_comment(db: Session, task: AutomationTask, outcome: DriveOutcome) -> str:
    from gtaf_factory.cli.stages import merge_request

    mr = merge_request(db, task.workflow_id) if task.workflow_id else None
    url = (mr or {}).get("mr_url") or "(see the workflow)"
    files = f"\nFiles not used: {task.last_error}" if task.last_error else ""
    return (
        f"Draft merge request ready for review: {url}\n"
        f"Workflow {str(task.workflow_id)[:8]}, cost {_cost(db, task.workflow_id)}. A person "
        "reviews and merges it; the factory never merges.\n\n"
        f"Decided automatically by the factory:\n{_decisions_text(outcome)}{files}"
    )


def dry_run_comment(db: Session, task: AutomationTask, outcome: DriveOutcome) -> str:
    return "\n".join(
        [
            "Dry run finished (AUTOMATION_DRY_RUN): the factory took this task, wrote the user "
            "stories, approved them, designed the change and checked the CI check list, then "
            "stopped before Engineering, because Engineering pushes a branch. Nothing was pushed "
            "and no MR was opened.",
            f"Workflow {str(task.workflow_id)[:8] if task.workflow_id else '-'}; cost "
            f"{_cost(db, task.workflow_id)}.",
            "",
            f"Decided automatically by the factory:\n{_decisions_text(outcome)}",
            "",
            "The task is back in 'to do'. With the dry run switched off, moving it to "
            "'ready for ai' runs it for real.",
        ]
    )


def failure_comment(
    db: Session, task: AutomationTask, outcome: DriveOutcome, state: WorkflowState | None
) -> str:
    lines = [
        f"The factory stopped working on this task: {task.last_error}",
        f"Workflow {str(task.workflow_id)[:8] if task.workflow_id else '-'} is at "
        f"{state.value if state else 'no workflow'}; cost {_cost(db, task.workflow_id)}.",
    ]
    report_text = _failure_text(db, task.workflow_id)
    if report_text:
        lines += ["", report_text[:4000]]
    lines += [
        "",
        f"Decided automatically by the factory:\n{_decisions_text(outcome)}",
        "",
        "To try again, move the task back to 'ready for ai' (a new workflow starts), or resume "
        "the workflow by hand from the factory menu.",
    ]
    return "\n".join(lines)


def _failure_text(db: Session, workflow_id: uuid.UUID | None) -> str:
    if workflow_id is None:
        return ""
    try:
        from rich.console import Console

        from gtaf_factory.cli.format import glyphs_for
        from gtaf_factory.cli.stages import failure_report
        from gtaf_factory.cli.ui.failure_card import render_failure_report

        found = failure_report(db, workflow_id)
        if found is None:
            return ""
        buffer = io.StringIO()
        Console(file=buffer, width=100, color_system=None).print(
            render_failure_report(found, glyphs_for("ascii", plain=True))
        )
        return buffer.getvalue().strip()
    except Exception:  # noqa: BLE001 - the short reason above still says what happened
        return ""


# ----- entry point ------------------------------------------------------------------------------


def run_service(*, once: bool = False, runner_id: str | None = None) -> int:
    from gtaf_factory.cli.context import default_session
    from gtaf_factory.factory_common.logging_setup import configure_logging

    try:
        configure_logging()
    except Exception:  # noqa: BLE001 - logging set-up is best effort
        pass
    name = runner_id or f"{socket.gethostname()}-{os.getpid()}"
    service = AutomationService(default_session, runner_id=name)

    def _stop(signum: int, _frame: Any) -> None:
        logger.warning("signal %s: stopping after the current step", signum)
        service.stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    logger.warning("automation service %s started", name)
    code = service.serve(once=once)
    with default_session() as db:
        switch.heartbeat(db, runner_id=name, status="stopped")
        db.commit()
    return code


__all__ = [
    "AutomationService",
    "DriveOutcome",
    "StepResult",
    "build_automation_context",
    "create_workflow",
    "default_driver",
    "dry_run_comment",
    "failure_comment",
    "mr_comment",
    "run_service",
]
