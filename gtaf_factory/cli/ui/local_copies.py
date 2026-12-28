"""Tables for the Local copies screens: the copies, a copy's versions, one version's details."""

from __future__ import annotations

from datetime import datetime

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs
from gtaf_factory.cli.ui.tables import ago
from gtaf_factory.orchestrator.local_copies.layout import format_size
from gtaf_factory.orchestrator.local_copies.models import CopyInfo, VersionInfo

STATUS_STYLES = {
    "SAVED": "ok",
    "IN_PROGRESS": "warn",
    "LOST": "err",
    "MISSING": "err",
}


def holder_text(holder: dict[str, object]) -> str:
    who = holder.get("workflow_id")
    if who:
        return f"in use by workflow {str(who)[:8]}"
    return f"in use ({holder.get('action', 'another process')})"


def _status_cell(copy: CopyInfo) -> Text:
    if copy.missing:
        return Text("missing", style="err")
    if copy.busy_by is not None:
        return Text(holder_text(copy.busy_by), style="warn")
    return Text("ready", style="ok")


def render_copies(copies: list[CopyInfo], now: datetime, g: Glyphs) -> RenderableType:
    """One row per local copy: what it is, how big, what it holds, whether it is in use."""
    table = Table(expand=False)
    table.add_column("#", justify="right", style="muted")
    table.add_column("Repository")
    table.add_column("Branch")
    table.add_column("Folder", overflow="fold")
    table.add_column("Size", justify="right")
    table.add_column("Versions", justify="right")
    table.add_column("Last used")
    table.add_column("Status")
    for number, copy in enumerate(copies, 1):
        versions = str(copy.saved_versions)
        if copy.in_progress_versions:
            versions += f" (+{copy.in_progress_versions} in progress)"
        table.add_row(
            str(number),
            copy.project_path,
            copy.base_branch,
            copy.folder,
            format_size(copy.size_bytes) if copy.size_bytes is not None else "-",
            versions,
            ago(copy.last_used_at, now),
            _status_cell(copy),
        )
    return table


def render_versions(versions: list[VersionInfo], now: datetime, g: Glyphs) -> RenderableType:
    table = Table(expand=False)
    table.add_column("#", justify="right", style="muted")
    table.add_column("Story")
    table.add_column("Branch", overflow="fold")
    table.add_column("Iterations", justify="right")
    table.add_column("Commit")
    table.add_column("State")
    table.add_column("When")
    for number, version in enumerate(versions, 1):
        label = f"{version.story_id} {version.story_title}".strip()
        table.add_row(
            str(number),
            label[:48],
            version.branch,
            str(len(version.iterations)),
            (version.final_sha or "-")[:7],
            Text(
                version.status.lower().replace("_", " "),
                style=STATUS_STYLES.get(version.status, ""),
            ),
            ago(version.decided_at or version.created_at, now),
        )
    return table


def render_version_details(version: VersionInfo, copy: CopyInfo, g: Glyphs) -> RenderableType:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("Story", f"{version.story_id} {version.story_title}".strip())
    grid.add_row(
        "State",
        Text(version.status.lower().replace("_", " "), style=STATUS_STYLES.get(version.status, "")),
    )
    if version.final_state:
        grid.add_row("Workflow ended", version.final_state)
    grid.add_row("Workflow", str(version.workflow_id))
    grid.add_row("Branch", version.branch)
    grid.add_row("Baseline", (version.baseline_sha or "not in the copy")[:12])
    grid.add_row("Final commit", (version.final_sha or "-")[:12])
    grid.add_row("Local copy", str(copy.path))
    if version.mr_url:
        link = Text(version.mr_url, style="accent underline")
        if version.mr_url.startswith(("https://", "http://")):
            link.stylize(f"link {version.mr_url}")
        grid.add_row("Draft MR", link)
    if version.decided_by:
        grid.add_row("Decided by", version.decided_by)
    iterations = Table(expand=False, title="Iterations", title_justify="left", title_style="key")
    iterations.add_column("#", justify="right")
    iterations.add_column("Commit")
    iterations.add_column("Run", overflow="fold")
    iterations.add_column("Fetched")
    for item in version.iterations:
        iterations.add_row(
            str(item.get("iteration")),
            str(item.get("commit_sha", ""))[:12],
            str(item.get("run_id") or ""),
            str(item.get("synced_at") or "")[:19].replace("T", " "),
        )
    return Group(grid, Text(), iterations)
