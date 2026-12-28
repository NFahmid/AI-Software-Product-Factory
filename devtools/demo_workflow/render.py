"""Showing a saved output: what it is, what it was made from, and how it differs from the last."""

from __future__ import annotations

import uuid
from typing import Any

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from devtools.demo_workflow.store import AGENTS, LABELS, DemoStore, Version
from gtaf_factory.cli.format import Glyphs, duration, tokens, usd
from gtaf_factory.cli.product import ProductView
from gtaf_factory.cli.ui.cards import render_product_card
from gtaf_factory.cli.ui.design_card import render_design_card
from gtaf_factory.cli.ui.stage_cards import render_ci, render_engineering, render_review

NIL = uuid.UUID(int=0)
MAX_DIFF_LINES = 18


def _id(value: object) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return NIL


def _story_for(store: DemoStore, version: Version) -> dict[str, Any] | None:
    """The user story this output was made from (the saved PM version it names, else the latest)."""
    number = version.inputs.get("pm")
    try:
        saved = store.get("pm", number) if number else store.latest("pm")
    except Exception:  # noqa: BLE001 - a missing story only means less context on the card
        saved = store.latest("pm")
    return None if saved is None else dict(saved.content["user_story"])


# ----- the body -----------------------------------------------------------------------------------


def render_body(version: Version, store: DemoStore, g: Glyphs) -> RenderableType:
    manifest = store.manifest() if store.exists() else {}
    lineages = manifest.get("lineages") or {}
    story = _story_for(store, version)
    criteria = [str(c) for c in (story or {}).get("acceptance_criteria") or []]
    if version.agent == "pm":
        return render_product_card(
            ProductView(
                workflow_id=_id(manifest.get("workflow_id")),
                title=str(manifest.get("title", "")),
                opportunity=version.content["opportunity"],
                opportunity_artefact_id=_id(lineages.get("opportunity")),
                opportunity_version=version.version,
                story=version.content["user_story"],
                story_artefact_id=_id(lineages.get("user_story")),
                story_version=1,  # the saved version is named in the header, not as a "revision"
                run=None,
            ),
            g,
        )
    if version.agent == "design":
        return render_design_card(version.content, story, g, version.version)
    if version.agent == "engineering":
        return Group(
            render_engineering(version.content["engineering_run"], g),
            render_ci(version.content["ci_result"], g),
        )
    return render_review(version.content, g, criteria)


# ----- the header ---------------------------------------------------------------------------------


def render_header(version: Version, store: DemoStore, g: Glyphs) -> RenderableType:
    meta = version.meta
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    title = Text.assemble(
        (f"{LABELS[version.agent]} v{version.version}", "brand"),
        (f"  {version.kind}  {version.created_at}", "muted"),
    )
    if version.note:
        grid.add_row("Change", version.note)
    if version.inputs:
        grid.add_row(
            "Made from",
            f" {g.dot} ".join(f"{LABELS[a]} v{n}" for a, n in version.inputs.items()),
        )
    if meta.get("model"):
        cost = usd(meta["cost_usd"]) if meta.get("cost_usd") is not None else "cost not reported"
        grid.add_row(
            "Run",
            f"{meta['model']} {g.dot} tokens in {tokens(meta.get('input_tokens'))} / out "
            f"{tokens(meta.get('output_tokens'))} {g.dot} {cost} {g.dot} "
            f"{duration(meta.get('duration_seconds'))}"
            + (f" {g.dot} {meta['retries']} retries" if meta.get("retries") else ""),
        )
    code = version.code
    if code:
        grid.add_row(
            "Code",
            f"prompt {code.get('prompt_version') or '?'} {g.dot} "
            f"source {code.get('source_sha', '?')} {g.dot} git {code.get('git_head') or '?'}",
        )
    parts: list[RenderableType] = [title, grid]
    for agent, used, latest in store.stale_inputs(version):
        parts.append(
            Text(
                f"{g.failed} Made from {LABELS[agent]} v{used}; v{latest} exists now. "
                f"Run `factory demo run {version.agent}` to catch up.",
                style="warn",
            )
        )
    return Group(*parts)


# ----- what changed -------------------------------------------------------------------------------


def _flatten(content: dict[str, Any], prefix: str = "", depth: int = 0) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in content.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and depth < 1:
            out.update(_flatten(value, f"{name}.", depth + 1))
        else:
            out[name] = value
    return out


def diff_lines(previous: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Which fields differ between two outputs, one line each (sizes for lists, else "changed")."""
    old, new = _flatten(previous), _flatten(current)
    lines: list[str] = []
    for key in sorted(old.keys() | new.keys()):
        if old.get(key) == new.get(key):
            continue
        if key not in old:
            lines.append(f"+ {key}: added")
        elif key not in new:
            lines.append(f"- {key}: removed")
        elif isinstance(old[key], list) and isinstance(new[key], list):
            lines.append(f"~ {key}: {len(old[key])} items -> {len(new[key])} items")
        else:
            lines.append(f"~ {key}: changed")
    return lines


def render_diff(previous: Version | None, current: Version) -> RenderableType:
    if previous is None:
        return Text("First saved version: nothing to compare with.", style="muted")
    lines = diff_lines(previous.content, current.content)
    if not lines:
        return Text(f"Identical to v{previous.version}.", style="muted")
    shown = lines[:MAX_DIFF_LINES]
    more = len(lines) - len(shown)
    parts: list[RenderableType] = [Text(f"Changed since v{previous.version}", style="key")]
    parts += [Text(f"  {line}") for line in shown]
    if more > 0:
        parts.append(Text(f"  ... and {more} more", style="muted"))
    return Group(*parts)


# ----- overviews ----------------------------------------------------------------------------------


def render_status(store: DemoStore, g: Glyphs) -> RenderableType:
    manifest = store.manifest()
    head = Table.grid(padding=(0, 2))
    head.add_column(style="muted", no_wrap=True)
    head.add_column(overflow="fold")
    head.add_row("Workflow", str(manifest.get("workflow_id")))
    head.add_row("Title", str(manifest.get("title", "")))
    head.add_row("Project", str(manifest.get("project", "")))
    head.add_row("State", str(manifest.get("state", "unknown")))
    table = Table(expand=False)
    for column in ("Agent", "Latest", "Kind", "Saved", "Made from", "Model", "Prompt", "Re-run"):
        table.add_column(column, overflow="fold")
    for agent in AGENTS:
        latest = store.latest(agent)
        if latest is None:
            table.add_row(LABELS[agent], "-", "", "", "", "", "", "")
            continue
        stale = store.stale_inputs(latest)
        made_from = ", ".join(f"{LABELS[a]} v{n}" for a, n in latest.inputs.items()) or "-"
        if stale:
            made_from += f"  {g.failed} stale"
        table.add_row(
            LABELS[agent],
            f"v{latest.version} ({len(store.numbers(agent))} saved)",
            latest.kind,
            latest.created_at[:19].replace("T", " "),
            made_from,
            str(latest.meta.get("model", "")),
            str(latest.code.get("prompt_version", "")),
            "yes" if agent != "engineering" else "no (full run only)",
        )
    return Group(head, Text(), table)


def render_versions(agent: str, store: DemoStore, g: Glyphs) -> RenderableType:
    table = Table(title=f"{LABELS[agent]} versions", title_justify="left", expand=False)
    for column in ("Ver", "Kind", "Saved", "Made from", "Prompt", "Source", "Cost", "Change"):
        table.add_column(column, overflow="fold")
    for v in store.versions(agent):
        cost = v.meta.get("cost_usd")
        table.add_row(
            f"v{v.version}",
            v.kind,
            v.created_at[:19].replace("T", " "),
            ", ".join(f"{LABELS[a]} v{n}" for a, n in v.inputs.items()) or "-",
            str(v.code.get("prompt_version", "")),
            str(v.code.get("source_sha", "")),
            usd(cost) if cost is not None else "-",
            v.note,
        )
    return table
