"""What full automation is doing, read from the database (for the menu and ``factory automation``).

Reads only. The same numbers decide whether the service may start a new task (``budget_block``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.automation.limits import AutomationLimits
from gtaf_factory.database.models.automation import (
    OPEN_TASK_STATES,
    AutomationSession,
    AutomationTask,
    AutomationTaskState,
)
from gtaf_factory.orchestrator.costs import CostSummaryService

#: A service heartbeat older than this means the service is not running.
HEARTBEAT_STALE = timedelta(minutes=3)


@dataclass(frozen=True)
class AutomationStatus:
    enabled: bool
    session: AutomationSession | None
    limits: AutomationLimits
    repos: list[switch.AutomationRepo]
    runner_id: str | None
    runner_status: str | None
    heartbeat_at: datetime | None
    service_alive: bool
    spent_today_usd: float
    tasks_today: int
    open_mrs: dict[uuid.UUID, int] = field(default_factory=dict)
    open_tasks: list[AutomationTask] = field(default_factory=list)
    recent_tasks: list[AutomationTask] = field(default_factory=list)


def day_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def spent_today(db: Session, now: datetime | None = None) -> float:
    """What the workflows of tasks started today (UTC) have cost so far."""
    ids = [
        wid
        for wid in db.execute(
            select(AutomationTask.workflow_id).where(
                AutomationTask.created_at >= day_start(now),
                AutomationTask.workflow_id.is_not(None),
            )
        ).scalars()
        if wid is not None
    ]
    costs = CostSummaryService(db)
    return float(sum(costs.for_workflow(wid).total_cost_usd for wid in ids))


def tasks_today(db: Session, now: datetime | None = None) -> int:
    return int(
        db.scalar(
            select(func.count())
            .select_from(AutomationTask)
            .where(AutomationTask.created_at >= day_start(now))
        )
        or 0
    )


def open_mrs(db: Session) -> dict[uuid.UUID, int]:
    rows = db.execute(
        select(AutomationTask.repo_connection_id, func.count())
        .where(AutomationTask.state == AutomationTaskState.MR_READY.value)
        .group_by(AutomationTask.repo_connection_id)
    ).all()
    return {repo: int(n) for repo, n in rows if repo is not None}


def budget_block(db: Session, limits: AutomationLimits, now: datetime | None = None) -> str | None:
    """Why no new task may start now (daily spend or count), or None."""
    spent = spent_today(db, now)
    if spent >= limits.daily_budget_usd:
        return (
            f"today's budget is used (${spent:.2f} of ${limits.daily_budget_usd:.2f}); "
            "new tasks start tomorrow (UTC)"
        )
    count = tasks_today(db, now)
    if count >= limits.max_tasks_per_day:
        return f"{count} tasks were started today, the most allowed; new tasks start tomorrow (UTC)"
    return None


def status(db: Session, now: datetime | None = None) -> AutomationStatus:
    now = now or datetime.now(UTC)
    row = switch.state(db)
    open_rows = list(
        db.execute(
            select(AutomationTask)
            .where(AutomationTask.state.in_(OPEN_TASK_STATES))
            .order_by(AutomationTask.created_at)
        ).scalars()
    )
    recent = list(
        db.execute(
            select(AutomationTask).order_by(AutomationTask.created_at.desc()).limit(15)
        ).scalars()
    )
    beat = row.runner_heartbeat_at
    return AutomationStatus(
        enabled=bool(row.enabled and row.session_id),
        session=switch.active_session(db),
        limits=switch.current_limits(db),
        repos=switch.repos(db),
        runner_id=row.runner_id,
        runner_status=row.runner_status,
        heartbeat_at=beat,
        service_alive=bool(
            beat and now - beat <= HEARTBEAT_STALE and row.runner_status != "stopped"
        ),
        spent_today_usd=spent_today(db, now),
        tasks_today=tasks_today(db, now),
        open_mrs=open_mrs(db),
        open_tasks=open_rows,
        recent_tasks=recent,
    )


def status_lines(s: AutomationStatus) -> list[str]:
    """The status as plain lines (``factory automation status`` and the menu)."""
    lines = []
    if s.enabled and s.session is not None:
        lines.append(
            f"Full automation: ON since {s.session.enabled_at:%Y-%m-%d %H:%M} UTC, "
            f"on behalf of {s.session.enabled_by}"
        )
    else:
        lines.append("Full automation: OFF (workflows run only when a person starts them)")
    if s.service_alive:
        lines.append(f"Service: running ({s.runner_id}): {s.runner_status or 'idle'}")
    elif s.heartbeat_at is not None:
        lines.append(
            f"Service: NOT RUNNING (last seen {s.heartbeat_at:%Y-%m-%d %H:%M} UTC). "
            "Start it: sudo systemctl start gtaf-factory-automation"
        )
    else:
        lines.append(
            "Service: never started (factory automation serve, or the systemd unit "
            "gtaf-factory-automation)"
        )
    lim = s.limits
    lines.append(
        f"Today: {s.tasks_today} of {lim.max_tasks_per_day} tasks, "
        f"${s.spent_today_usd:.2f} of ${lim.daily_budget_usd:.2f}"
    )
    lines.append("Repositories:")
    if not s.repos:
        lines.append("  none connected")
    for repo in s.repos:
        state = "enabled" if repo.enabled else "off"
        backlog = f"backlog list {repo.backlog_list_id}" if repo.backlog_list_id else "no backlog"
        mrs = s.open_mrs.get(repo.connection_id, 0)
        cap = lim.max_open_mrs_per_repo
        open_mrs = f"{mrs} of {cap} Draft MRs open" if cap else f"{mrs} Draft MRs open (no limit)"
        lines.append(f"  {repo.label:<24} {state:<8} {backlog:<24} {open_mrs}")
    lines.append("Working on:" if s.open_tasks else "Working on: nothing")
    for task in s.open_tasks:
        wid = str(task.workflow_id)[:8] if task.workflow_id else "-"
        lines.append(f"  {task.state:<14} {wid}  {task.title[:70]}")
    return lines


def task_line(task: AutomationTask) -> str:
    wid = str(task.workflow_id)[:8] if task.workflow_id else "--------"
    when = f"{task.created_at:%m-%d %H:%M}" if task.created_at else ""
    why = f"  ({task.last_error[:80]})" if task.last_error else ""
    return f"{when}  {task.state:<14} {wid}  {task.title[:60]}{why}"


def decision_line(event: Any) -> str:
    meta = event.event_metadata or {}
    when = f"{event.timestamp:%m-%d %H:%M}" if event.timestamp else ""
    return (
        f"{when}  {str(event.workflow_id)[:8]}  {meta.get('gate', '?'):<18} "
        f"{meta.get('decision', '?'):<9} {str(meta.get('summary', ''))[:90]}"
        f"  [for {meta.get('on_behalf_of', '?')}]"
    )


__all__ = [
    "HEARTBEAT_STALE",
    "AutomationStatus",
    "budget_block",
    "decision_line",
    "open_mrs",
    "spent_today",
    "status",
    "status_lines",
    "task_line",
    "tasks_today",
]
