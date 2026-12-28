"""Spend over time: this month and all time, per agent and per model.

Real database (one rolled-back transaction per test). The development database may hold real
runs, so every test places its executions in the year 2001 and reads only that window; the
all-time test compares against a baseline taken first.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.costs import CostCoverage, UsageReportService, month_window

BERLIN = ZoneInfo("Europe/Berlin")


def make_workflow(db: Session) -> Workflow:
    workflow = Workflow(name="usage test", created_by="test")
    db.add(workflow)
    db.flush()
    return workflow


def record(
    db: Session,
    workflow: Workflow,
    started: datetime,
    *,
    agent: str = "product_manager",
    model: str | None = "deepseek/deepseek-v4-pro",
    cost: str | None = "0.01",
    tokens: tuple[int | None, int | None] = (100, 20),
    fail: bool = False,
    finish: bool = True,
):
    service = AgentExecutionService(db)
    execution = service.start(workflow.workflow_id, agent, model=model, provider="openrouter")
    execution.started_at = started
    amount = None if cost is None else Decimal(cost)
    if fail:
        service.fail(
            execution,
            "boom",
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            estimated_cost=amount,
        )
    elif finish:
        service.complete(
            execution,
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            estimated_cost=amount,
        )
    db.flush()
    return execution


def at(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


def report_for(db: Session, now: datetime, zone=None):  # type: ignore[no-untyped-def]
    return UsageReportService(db, zone, clock=lambda: now).report()


# ----- month boundaries -----


def test_month_window_is_cut_at_utc_midnight_in_utc() -> None:
    start, end, name = month_window(at(2001, 2, 15, 12), UTC)
    assert (start, end) == (at(2001, 2, 1), at(2001, 3, 1))
    assert name == "UTC"


def test_month_window_rolls_over_the_year() -> None:
    start, end, _ = month_window(at(2001, 12, 31, 23, 59), UTC)
    assert (start, end) == (at(2001, 12, 1), at(2002, 1, 1))


def test_month_window_in_a_zone_uses_wall_clock_midnight_across_a_dst_change() -> None:
    # Berlin: CET (UTC+1) in March until the 25th, CEST (UTC+2) from then on.
    start, end, name = month_window(at(2001, 3, 10, 12), BERLIN)
    assert start == at(2001, 2, 28, 23)  # 1 March 00:00 CET
    assert end == at(2001, 3, 31, 22)  # 1 April 00:00 CEST
    assert name == "Europe/Berlin"


def test_a_late_utc_run_belongs_to_the_next_month_in_a_zone_ahead_of_utc(db: Session) -> None:
    workflow = make_workflow(db)
    # 31 March 23:30 UTC is 1 April 01:30 in Berlin (CEST).
    record(db, workflow, at(2001, 3, 31, 23, 30), cost="1.00")
    record(db, workflow, at(2001, 4, 10, 9), cost="2.00")

    in_utc = report_for(db, at(2001, 4, 15), UTC).month.totals
    in_berlin = report_for(db, at(2001, 4, 15), BERLIN).month.totals

    assert in_utc.cost_usd == Decimal("2.00")
    assert in_berlin.cost_usd == Decimal("3.00")


def test_the_system_local_month_contains_now_and_starts_at_local_midnight() -> None:
    now = datetime.now(UTC)
    start, end, name = month_window(now, None)
    assert start <= now < end
    local_start = start.astimezone()
    assert (local_start.day, local_start.hour, local_start.minute) == (1, 0, 0)
    assert name


def test_the_month_window_is_half_open(db: Session) -> None:
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 1), cost="1.00")  # first instant of May: in
    record(db, workflow, at(2001, 6, 1), cost="4.00")  # first instant of June: out
    totals = report_for(db, at(2001, 5, 20), UTC).month.totals
    assert totals.cost_usd == Decimal("1.00")
    assert totals.executions == 1


# ----- sums, nulls, breakdowns -----


def test_null_costs_are_counted_but_never_priced(db: Session) -> None:
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 2), cost="0.50")
    record(db, workflow, at(2001, 5, 3), cost=None)
    record(db, workflow, at(2001, 5, 4), cost=None, finish=False)  # still running

    totals = report_for(db, at(2001, 5, 20), UTC).month.totals

    assert totals.executions == 3
    assert totals.executions_without_cost == 2
    assert totals.cost_usd == Decimal("0.50")
    assert totals.coverage is CostCoverage.PARTIAL


def test_coverage_full_none_and_empty(db: Session) -> None:
    workflow = make_workflow(db)
    assert report_for(db, at(2001, 7, 20), UTC).month.totals.coverage is CostCoverage.NONE_RUN

    record(db, workflow, at(2001, 8, 2), cost=None, tokens=(30, 5))
    none = report_for(db, at(2001, 8, 20), UTC).month.totals
    assert none.coverage is CostCoverage.NONE
    assert (none.input_tokens, none.output_tokens) == (30, 5)  # tokens are still known

    record(db, workflow, at(2001, 9, 2), cost="0.25")
    assert report_for(db, at(2001, 9, 20), UTC).month.totals.coverage is CostCoverage.FULL


def test_a_failed_run_still_counts_what_it_spent(db: Session) -> None:
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 2), cost="0.40", fail=True)
    assert report_for(db, at(2001, 5, 20), UTC).month.totals.cost_usd == Decimal("0.40")


def test_missing_token_counts_add_nothing(db: Session) -> None:
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 2), tokens=(None, None))
    record(db, workflow, at(2001, 5, 3), tokens=(10, 4))
    totals = report_for(db, at(2001, 5, 20), UTC).month.totals
    assert (totals.input_tokens, totals.output_tokens) == (10, 4)


def test_breakdown_per_agent_and_per_model(db: Session) -> None:
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 2), agent="product_manager", model="m/a", cost="1.00")
    record(db, workflow, at(2001, 5, 3), agent="product_manager", model="m/b", cost="0.50")
    record(db, workflow, at(2001, 5, 4), agent="reviewer", model="m/b", cost=None)
    record(db, workflow, at(2001, 5, 5), agent="engineer", model=None, cost="2.00")

    month = report_for(db, at(2001, 5, 20), UTC).month

    agents = {b.key: b.totals for b in month.by_agent}
    assert agents["product_manager"].cost_usd == Decimal("1.50")
    assert agents["product_manager"].executions == 2
    assert agents["reviewer"].executions_without_cost == 1
    assert agents["engineer"].cost_usd == Decimal("2.00")
    assert [b.key for b in month.by_agent][0] == "engineer"  # most expensive first

    models = {b.key: b.totals for b in month.by_model}
    assert models["m/b"].executions == 2
    assert models["m/b"].cost_usd == Decimal("0.50")
    assert models["(unknown model)"].cost_usd == Decimal("2.00")
    # Both breakdowns add up to the period total.
    assert sum(b.totals.cost_usd for b in month.by_model) == month.totals.cost_usd


def test_engineering_spend_is_counted_once(db: Session) -> None:
    """The engineering run artefact also carries ``spent``; only the execution row is summed."""
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 2), agent="engineer", cost="0.75", tokens=(900, 300))
    ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.ENGINEERING_RUN,
        content={
            "iteration": 1,
            "spent": {"input_tokens": 900, "output_tokens": 300, "estimated_cost_usd": 0.75},
        },
        produced_by="engineer",
    )
    totals = report_for(db, at(2001, 5, 20), UTC).month.totals
    assert totals.cost_usd == Decimal("0.75")
    assert (totals.input_tokens, totals.output_tokens) == (900, 300)
    assert totals.executions == 1


def test_all_time_includes_every_month(db: Session) -> None:
    workflow = make_workflow(db)
    now = at(2001, 5, 20)
    before = report_for(db, now, UTC).all_time.totals

    record(db, workflow, at(2001, 1, 5), cost="1.00")
    record(db, workflow, at(2001, 5, 5), cost="2.00")
    after = report_for(db, now, UTC)

    assert after.all_time.totals.cost_usd - before.cost_usd == Decimal("3.00")
    assert after.all_time.totals.executions - before.executions == 2
    assert after.month.totals.cost_usd == Decimal("2.00")
    assert after.timezone == "UTC"


def test_a_period_can_be_cut_anywhere(db: Session) -> None:
    workflow = make_workflow(db)
    record(db, workflow, at(2001, 5, 2), cost="1.00")
    record(db, workflow, at(2001, 5, 9), cost="2.00")
    period = UsageReportService(db).period(
        "week", at(2001, 5, 8), at(2001, 5, 8) + timedelta(days=7)
    )
    assert period.totals.cost_usd == Decimal("2.00")
