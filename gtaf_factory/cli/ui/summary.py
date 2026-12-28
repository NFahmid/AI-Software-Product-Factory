"""The end-of-workflow cost summary: per stage and per iteration, then the workflow total.

Built from ``gtaf_factory.orchestrator.costs.WorkflowCost`` (the same data ``GET /workflows/{id}`` returns);
the CLI computes nothing of its own. A run without a reported cost shows ``unknown`` and the total
says it is a lower bound.
"""

from __future__ import annotations

from rich.console import Group, RenderableType
from rich.text import Text

from gtaf_factory.cli.format import Glyphs, duration, tokens, usd
from gtaf_factory.cli.ui.theme import minimal_table
from gtaf_factory.orchestrator.costs import WorkflowCost


def render_workflow_summary(cost: WorkflowCost, g: Glyphs) -> RenderableType:
    if not cost.agents:
        return Text("No agent ran, so nothing was spent.", style="muted")
    table = minimal_table(title="Cost by stage and iteration", expand=False)
    table.add_column("Stage")
    table.add_column("Run")
    table.add_column("Model", overflow="ellipsis", max_width=30)
    table.add_column("Tokens in", justify="right")
    table.add_column("Tokens out", justify="right")
    table.add_column("Cost", justify="right")
    table.add_column("Time", justify="right")
    for agent in cost.agents:
        for run in agent.runs:
            status = "" if run.status == "SUCCEEDED" else f" ({run.status.lower()})"
            table.add_row(
                agent.display_name,
                run.label + status,
                run.model or "-",
                tokens(run.input_tokens),
                tokens(run.output_tokens),
                usd(run.cost_usd) if run.cost_usd is not None else "not reported",
                duration(run.duration_seconds),
            )
    table.add_section()
    total = usd(cost.total_cost_usd) if cost.has_cost else "not reported"
    if cost.has_cost and not cost.complete:
        total = f"{g.at_least} {total}"
    table.add_row(
        "Total",
        f"{cost.run_count} run{'s' if cost.run_count != 1 else ''}",
        "",
        f"{cost.input_tokens:,}",
        f"{cost.output_tokens:,}",
        total,
        duration(cost.duration_seconds),
        style="key",
    )
    parts: list[RenderableType] = [table]
    if cost.note:
        parts.append(Text(cost.note, style="warn"))
    return Group(*parts)
