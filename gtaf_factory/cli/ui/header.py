"""The start-up header, minimalist home strip, and full ``/status`` card."""

from __future__ import annotations

from rich import box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import UNICODE_GLYPHS, Glyphs, cost_text
from gtaf_factory.cli.info import StartupInfo
from gtaf_factory.database.models.workflow import WorkflowState


def waiting_text(info: StartupInfo, g: Glyphs = UNICODE_GLYPHS) -> str:
    approval = info.waiting.get(WorkflowState.AWAITING_PRODUCT_APPROVAL, 0)
    review = info.waiting.get(WorkflowState.AWAITING_HUMAN_REVIEW, 0)
    intervention = info.waiting.get(WorkflowState.HUMAN_INTERVENTION_REQUIRED, 0)
    if not (approval or review or intervention):
        return "nothing waiting on you"
    return (
        f"{approval} awaiting product approval {g.dot} {review} awaiting human review {g.dot} "
        f"{intervention} human intervention required"
    )


def waiting_total(info: StartupInfo) -> int:
    return info.waiting.get(WorkflowState.AWAITING_PRODUCT_APPROVAL, 0) + info.waiting.get(
        WorkflowState.HUMAN_INTERVENTION_REQUIRED, 0
    )


def spend_lines(info: StartupInfo, g: Glyphs) -> list[str]:
    if info.usage is None:
        return ["unknown (database not readable)"]
    month = cost_text(info.usage.month.totals, "this month", g)
    total = cost_text(info.usage.all_time.totals, "all time", g)
    return [month, total, f"months are cut in {info.timezone}"]


def _pill(label: str, enabled: bool, g: Glyphs) -> Text:
    mark = g.running if enabled else g.pending
    style = "ok" if enabled else "muted"
    return Text.assemble((f"{mark} ", style), (label, "key" if enabled else "muted"))


def render_home_header(
    info: StartupInfo,
    g: Glyphs,
    *,
    design_approval: bool = False,
    auto_setup: bool = True,
    local_copies_on: bool = False,
    self_improve_on: bool = False,
    live_preview_on: bool = False,
    automation_on: bool = False,
) -> RenderableType:
    """Compact, minimalist status strip for the Home screen."""
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")

    mode_symbol = g.running if info.push_mode == "live push" else g.pending
    mode_style = "ok" if info.push_mode == "live push" else "warn"
    spend = spend_lines(info, g)[0]

    target = Text()
    target.append(f"{info.target_project} {g.arrow} {info.base_branch}", style="key")
    target.append(f"   {mode_symbol} {info.push_mode}", style=mode_style)
    target.append(f"   {g.dot}   {spend}", style="muted")
    grid.add_row("Target", target)

    pills = Text()
    entries = [
        ("Design gate", design_approval),
        ("Auto-setup", auto_setup),
        ("Local copies", local_copies_on),
        ("Live preview", live_preview_on),
        ("Self-improve", self_improve_on),
        ("Full automation", automation_on),
    ]
    for idx, (label, on) in enumerate(entries):
        if idx:
            pills.append(f"  {g.dot}  ", style="muted")
        pills.append_text(_pill(label, on, g))
    grid.add_row("Toggles", pills)

    db_badge = (
        Text(f"{g.ok} db ready", style="ok")
        if info.database_ok
        else Text(f"{g.failed} db offline", style="err")
    )
    title = Text.assemble(
        ("◆ ", "brand"),
        ("AI Software Factory", "brand"),
        (f"  v{info.version}", "muted"),
    )
    subtitle = Text.assemble((f"{info.actor_id}  ", "muted"), db_badge)
    panel = Panel(
        grid,
        title=title,
        subtitle=subtitle,
        title_align="left",
        subtitle_align="right",
        border_style="accent" if info.database_ok else "err",
        box=box.ROUNDED,
        padding=(0, 1),
    )

    parts: list[RenderableType] = [panel]
    actionable = waiting_total(info)
    review_ready = info.waiting.get(WorkflowState.AWAITING_HUMAN_REVIEW, 0)
    if actionable:
        parts.append(Text(f"  {g.running} {waiting_text(info, g)}", style="warn"))
    elif review_ready:
        parts.append(
            Text(
                f"  {g.ok} {review_ready} Draft MR{'s' if review_ready != 1 else ''} awaiting human review in GitLab",
                style="ok",
            )
        )
    return Group(*parts)


def render_header(info: StartupInfo, g: Glyphs) -> RenderableType:
    """Full system overview card shown by ``/status`` and System Info."""
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")

    db = (
        Text(f"{g.ok} connected", style="ok")
        if info.database_ok
        else Text(f"{g.failed} not reachable", style="err")
    )
    grid.add_row("Database", db)
    grid.add_row(
        "LLM",
        f"{info.llm_provider} {g.dot} PM {info.pm_model} {g.dot} Design {info.design_model}",
    )
    grid.add_row("", f"Reviewer {info.reviewer_model} {g.dot} OpenCode {info.opencode_model}")
    mode_style = "ok" if info.push_mode == "live push" else "warn"
    target = Text(f"{info.target_project} {g.arrow} {info.base_branch}")
    target.append(f"  {g.dot} bot branches {info.bot_branch_prefix}*  {g.dot} ", style="muted")
    target.append(info.push_mode, style=mode_style)
    grid.add_row("Target", target)
    if info.factory_branch:
        grid.add_row("Factory repo", f"branch {info.factory_branch}")
    spend = spend_lines(info, g)
    grid.add_row("Spend", spend[0])
    for extra in spend[1:]:
        grid.add_row("", Text(extra, style="muted"))
    grid.add_row("You", f"{info.actor_id} ({info.actor_source})")
    grid.add_row("Waiting", waiting_text(info, g))

    title = Text.assemble(("AI Software Factory", "brand"), (f"  v{info.version}", "muted"))
    return Panel(
        grid,
        title=title,
        title_align="left",
        border_style="accent",
        box=box.ROUNDED,
        padding=(0, 1),
    )


def render_status_line(info: StartupInfo, g: Glyphs) -> RenderableType:
    """The compact form for ``/status``: the same facts as the header, as a panel."""
    return Group(render_header(info, g))
