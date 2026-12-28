"""``/cost`` and the Cost report menu entry: spend this month and all time."""

from __future__ import annotations

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.tables import render_usage_report
from gtaf_factory.orchestrator.costs import UsageReportService


def show_cost(ctx: CliContext) -> None:
    """Print the spend report (what ``/cost`` shows, wherever you are)."""
    with ctx.session() as db:
        report = UsageReportService(db, ctx.zone, clock=ctx.clock).report()
    ctx.console.print(render_usage_report(report, ctx.glyphs))


def cost_screen(ctx: CliContext) -> None:
    """The Cost report screen: stays until you go back."""
    begin_screen(ctx, "Cost report")
    show_cost(ctx)
    wait_back(ctx)
