"""Tables and trees: the spend report, the workflow list and the traceability chain."""

from __future__ import annotations

from datetime import datetime

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from gtaf_factory.cli.format import Glyphs, cost_text, tokens, usd
from gtaf_factory.cli.queries import WorkflowRow
from gtaf_factory.cli.ui.theme import minimal_table, state_badge
from gtaf_factory.orchestrator.costs import (
    Breakdown,
    CostCoverage,
    PeriodUsage,
    SpendTotals,
    UsageReport,
)
from gtaf_factory.orchestrator.engineer.resume import ResumeBudget
from gtaf_factory.orchestrator.traceability.graph import FullChain
from gtaf_factory.orchestrator.traceability.models import TraceNode

STATE_STYLES = {
    "AWAITING_PRODUCT_APPROVAL": "warn",
    "AWAITING_HUMAN_REVIEW": "warn",
    "HUMAN_INTERVENTION_REQUIRED": "err",
    "FAILED": "err",
}


def cost_cell(totals: SpendTotals | None, g: Glyphs) -> str:
    """A cost in a table cell: exact, a lower bound (``≥``), or not recorded; never invented."""
    if totals is None:
        return "-"
    coverage = totals.coverage
    if coverage is CostCoverage.FULL or coverage is CostCoverage.NONE_RUN:
        return usd(totals.cost_usd)
    if coverage is CostCoverage.PARTIAL:
        return f"{g.at_least} {usd(totals.cost_usd)}"
    return "not recorded"


def resumes_cell(budget: ResumeBudget | None) -> Text:
    """``3/10`` resumes used; red and "limit reached" when no more are allowed."""
    if budget is None:
        return Text("")
    used = f"{budget.resumed}/{budget.limit}"
    if budget.exhausted:
        return Text(f"{used} limit reached", style="err")
    return Text(used)


def ago(then: datetime, now: datetime) -> str:
    seconds = max(0, int((now - then).total_seconds()))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _breakdown_table(title: str, key_title: str, rows: tuple[Breakdown, ...], g: Glyphs) -> Table:
    table = minimal_table(title=title, expand=False)
    table.add_column(key_title)
    table.add_column("Runs", justify="right")
    table.add_column("Tokens in", justify="right")
    table.add_column("Tokens out", justify="right")
    table.add_column("Cost", justify="right")
    for row in rows:
        t = row.totals
        table.add_row(
            row.key,
            str(t.executions),
            tokens(t.input_tokens),
            tokens(t.output_tokens),
            cost_cell(t, g),
        )
    return table


def render_period(period: PeriodUsage, text_period: str, g: Glyphs) -> RenderableType:
    head = Text(cost_text(period.totals, text_period, g), style="key")
    if not period.totals.executions:
        return head
    return Group(
        head,
        _breakdown_table("By agent", "Agent", period.by_agent, g),
        _breakdown_table("By model", "Model", period.by_model, g),
    )


def render_usage_report(report: UsageReport, g: Glyphs) -> RenderableType:
    parts: list[RenderableType] = [
        render_period(report.month, "this month", g),
        Text(),
        render_period(report.all_time, "all time", g),
        Text(),
        Text(
            f"Months are cut in {report.timezone}. Costs are what the provider reported "
            f"(estimates); a run without one is counted but never priced, so a total over "
            f"incomplete data is a lower bound ({g.at_least}).",
            style="muted",
        ),
    ]
    return Group(*parts)


def render_workflows(rows: list[WorkflowRow], now: datetime, g: Glyphs) -> RenderableType:
    if not rows:
        return Text("No workflows in progress.", style="muted")
    table = minimal_table(expand=False)
    table.add_column("#", justify="right", style="muted")
    table.add_column("ID", no_wrap=True, style="accent")
    table.add_column("Problem", overflow="ellipsis", max_width=44)
    table.add_column("State", no_wrap=True)
    show_resumes = any(row.resumes is not None for row in rows)
    if show_resumes:
        table.add_column("Resumes", no_wrap=True)
    table.add_column("Updated", no_wrap=True, style="muted")
    table.add_column("Cost", justify="right")
    for i, row in enumerate(rows, start=1):
        cells: list[str | Text] = [
            str(i),
            row.short_id,
            row.snippet,
            state_badge(row.state, g),
        ]
        if show_resumes:
            cells.append(resumes_cell(row.resumes))
        cells += [ago(row.updated_at, now), cost_cell(row.spend, g)]
        table.add_row(*cells)
    return table


def _label(node: TraceNode, g: Glyphs) -> Text:
    text = Text(node.type.value.replace("_", " ").title(), style="key")
    if node.display_id:
        text.append(f" {node.display_id}", style="accent")
    text.append(f" v{node.version}", style="muted")
    detail = (
        node.facts.get("title")
        or node.facts.get("decision")
        or node.facts.get("ci_status")
        or node.facts.get("run_status")
    )
    if detail:
        text.append(f"  {g.dot} {detail}")
    return text


def render_trace(
    chain: FullChain,
    g: Glyphs,
    problems: list[str] | None = None,
    resumes: ResumeBudget | None = None,
) -> RenderableType:
    """Research → Opportunity → Story → Design → each correction iteration → Draft MR."""
    root = Tree(Text(f"Workflow {chain.workflow_id}", style="brand"))
    for nodes in (chain.research, chain.opportunities, chain.epics, chain.stories, chain.designs):
        for node in nodes:
            root.add(_label(node, g))
    for it in chain.iterations:
        branch = root.add(Text(f"Iteration {it.iteration}", style="key"))
        for group in (it.tasks, it.engineering_runs, it.ci_results, it.reviews, it.escalations):
            for node in group:
                branch.add(_label(node, g))
        if it.commit_sha:
            branch.add(Text(f"commit {it.commit_sha[:12]}", style="muted"))
    for node in chain.merge_requests:
        leaf = root.add(_label(node, g))
        url = node.facts.get("mr_url")
        if url:
            leaf.add(Text(str(url), style="accent"))
    parts: list[RenderableType] = [root]
    if resumes is not None and resumes.resumed:
        text = f"Engineering resumes: {resumes.resumed} of {resumes.limit} used"
        if resumes.exhausted:
            parts.append(Text(f"{text}; the limit is reached.", style="err"))
        else:
            parts.append(Text(f"{text}; {resumes.remaining} left.", style="muted"))
    if problems:
        parts.append(Text("Linkage problems:", style="warn"))
        parts.extend(Text(f"  {g.dot} {p}", style="warn") for p in problems)
    return Group(*parts)
