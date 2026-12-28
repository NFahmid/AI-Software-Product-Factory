"""Spend over time: this month and all time, across every workflow. Read-only.

The source is the ``agent_executions`` table and nothing else. Every agent, the Engineer
included, records its tokens and reported cost on its execution row, so summing that table counts
each run once. (The run artefact's ``spent`` field is the same spend, already rolled into the
execution; it is deliberately not read here.)

* A cost is only ever what the provider reported. An execution without one is counted in
  ``executions_without_cost`` and never priced, so a total over incomplete data is a lower bound
  (see ``SpendTotals.coverage``).
* Month boundaries are wall-clock midnight of the first day in the configured timezone (the
  system's local time unless one is given), converted to UTC for the query.
* Executions are placed in a period by ``started_at``, failed and still-running ones included:
  a failed run still cost money.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution

#: Sort key for an execution that recorded no model.
UNKNOWN_MODEL = "(unknown model)"


class CostCoverage(enum.StrEnum):
    """How much of a period's spend is known."""

    NONE_RUN = "none_run"  # nothing ran in the period, so nothing was spent
    FULL = "full"  # every execution reported a cost
    PARTIAL = "partial"  # some did: the total is a lower bound
    NONE = "none"  # executions ran, but none reported a cost


@dataclass(frozen=True, slots=True)
class SpendTotals:
    executions: int
    executions_without_cost: int
    cost_usd: Decimal  # the sum of the reported costs only
    input_tokens: int
    output_tokens: int

    @property
    def coverage(self) -> CostCoverage:
        if self.executions == 0:
            return CostCoverage.NONE_RUN
        if self.executions_without_cost == 0:
            return CostCoverage.FULL
        if self.executions_without_cost == self.executions:
            return CostCoverage.NONE
        return CostCoverage.PARTIAL


@dataclass(frozen=True, slots=True)
class Breakdown:
    key: str
    totals: SpendTotals


@dataclass(frozen=True, slots=True)
class PeriodUsage:
    label: str
    start: datetime | None  # None: no lower bound (all time)
    end: datetime | None
    totals: SpendTotals
    by_agent: tuple[Breakdown, ...]
    by_model: tuple[Breakdown, ...]


@dataclass(frozen=True, slots=True)
class UsageReport:
    timezone: str  # the zone the month is cut in, for display
    month: PeriodUsage
    all_time: PeriodUsage


def month_window(now: datetime, zone: tzinfo | None = None) -> tuple[datetime, datetime, str]:
    """``[start, end)`` of the calendar month containing ``now`` (UTC instants) and the zone name.

    ``zone=None`` is the system's local time. Midnight is taken as wall-clock time in the zone
    (not as the current UTC offset), so a month containing a daylight-saving change is cut right.
    """
    if zone is None:
        local_now = now.astimezone()
        name = local_now.tzname() or "local time"

        def at(year: int, month: int) -> datetime:
            # A naive datetime is read as system local time by astimezone().
            return datetime(year, month, 1).astimezone().astimezone(UTC)

    else:
        local_now = now.astimezone(zone)
        name = getattr(zone, "key", None) or str(zone)

        def at(year: int, month: int) -> datetime:
            return datetime(year, month, 1, tzinfo=zone).astimezone(UTC)

    year, month = local_now.year, local_now.month
    next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
    return at(year, month), at(next_year, next_month), name


class UsageReportService:
    """Aggregates ``agent_executions`` into spend totals and breakdowns."""

    def __init__(
        self,
        db: Session,
        zone: tzinfo | None = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._db = db
        self._zone = zone
        self._clock = clock

    def report(self) -> UsageReport:
        start, end, zone_name = month_window(self._clock(), self._zone)
        return UsageReport(
            timezone=zone_name,
            month=self.period("This month", start, end),
            all_time=self.period("All time", None, None),
        )

    def period(self, label: str, start: datetime | None, end: datetime | None) -> PeriodUsage:
        """Totals and breakdowns of the executions that started in ``[start, end)``."""
        by_agent = self._grouped(AgentExecution.agent_type, start, end)
        by_model = self._grouped(AgentExecution.model, start, end, null_key=UNKNOWN_MODEL)
        return PeriodUsage(
            label=label,
            start=start,
            end=end,
            totals=_combine([b.totals for b in by_agent]),
            by_agent=by_agent,
            by_model=by_model,
        )

    def per_workflow(self, workflow_ids: list[uuid.UUID]) -> dict[uuid.UUID, SpendTotals]:
        """Totals of each given workflow (one query). A workflow with no execution is absent."""
        if not workflow_ids:
            return {}
        rows = self._db.execute(
            select(
                AgentExecution.workflow_id,
                func.count(AgentExecution.execution_id),
                func.count(AgentExecution.estimated_cost),
                func.sum(AgentExecution.estimated_cost),
                func.sum(AgentExecution.input_tokens),
                func.sum(AgentExecution.output_tokens),
            )
            .where(AgentExecution.workflow_id.in_(workflow_ids))
            .group_by(AgentExecution.workflow_id)
        ).all()
        return {
            workflow_id: SpendTotals(
                executions=executions,
                executions_without_cost=executions - with_cost,
                cost_usd=Decimal(cost or 0),
                input_tokens=int(tokens_in or 0),
                output_tokens=int(tokens_out or 0),
            )
            for workflow_id, executions, with_cost, cost, tokens_in, tokens_out in rows
        }

    def _grouped(
        self,
        column,  # type: ignore[no-untyped-def]
        start: datetime | None,
        end: datetime | None,
        null_key: str = "(none)",
    ) -> tuple[Breakdown, ...]:
        query = select(
            column,
            func.count(AgentExecution.execution_id),
            func.count(AgentExecution.estimated_cost),  # counts non-NULL values only
            func.sum(AgentExecution.estimated_cost),
            func.sum(AgentExecution.input_tokens),
            func.sum(AgentExecution.output_tokens),
        ).group_by(column)
        if start is not None:
            query = query.where(AgentExecution.started_at >= start)
        if end is not None:
            query = query.where(AgentExecution.started_at < end)
        rows = self._db.execute(query).all()
        result = [
            Breakdown(
                key=key if key is not None else null_key,
                totals=SpendTotals(
                    executions=executions,
                    executions_without_cost=executions - with_cost,
                    cost_usd=Decimal(cost or 0),
                    input_tokens=int(tokens_in or 0),
                    output_tokens=int(tokens_out or 0),
                ),
            )
            for key, executions, with_cost, cost, tokens_in, tokens_out in rows
        ]
        # Most expensive first, then by name: a stable order for display and tests.
        result.sort(key=lambda b: (-b.totals.cost_usd, b.key))
        return tuple(result)


def _combine(parts: list[SpendTotals]) -> SpendTotals:
    return SpendTotals(
        executions=sum(p.executions for p in parts),
        executions_without_cost=sum(p.executions_without_cost for p in parts),
        cost_usd=sum((p.cost_usd for p in parts), Decimal(0)),
        input_tokens=sum(p.input_tokens for p in parts),
        output_tokens=sum(p.output_tokens for p in parts),
    )
