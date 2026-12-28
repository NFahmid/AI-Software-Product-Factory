"""Cards: the PM output as something a person can decide on, and the run's own numbers."""

from __future__ import annotations

import json
from typing import Any

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs, duration, tokens, usd
from gtaf_factory.cli.product import ProductView
from gtaf_factory.orchestrator.costs import RunCost
from gtaf_factory.prompts.pm.v4 import DEFERRED_PREFIX


def _bullets(items: list[Any] | None, g: Glyphs) -> list[Text]:
    return [Text(f"  {g.dot} {item}") for item in (items or [])] or [Text("  none", style="muted")]


def _numbered(items: list[Any] | None) -> list[Text]:
    return [Text(f"  {i}. {item}") for i, item in enumerate(items or [], start=1)] or [
        Text("  none", style="muted")
    ]


def run_line(run: RunCost | None, g: Glyphs) -> str:
    """Model, tokens and cost of the PM run, with unknowns shown as unknown."""
    if run is None:
        return "no run on record"
    cost = usd(run.cost_usd) if run.cost_usd is not None else "cost not reported"
    retries = (
        f" {g.dot} {run.retries} retr{'ies' if run.retries != 1 else 'y'}" if run.retries else ""
    )
    return (
        f"{run.model or 'unknown model'} {g.dot} tokens in {tokens(run.input_tokens)} / "
        f"out {tokens(run.output_tokens)} {g.dot} {cost} {g.dot} "
        f"{duration(run.duration_seconds)}{retries}"
    )


def _grounding_section(story: dict, g: Glyphs) -> list[RenderableType]:
    """What the story changes in the existing product, conflicts first (WS2).

    The audit of six Flutter merge requests found stories approved without anyone seeing that they
    replaced existing navigation or reused a word the code used for something else; the approver
    now sees overlaps, before -> after changes, what must not change, and the names the repository
    profile does not know.
    """
    parts: list[RenderableType] = []
    overlaps = [o for o in story.get("overlaps") or [] if isinstance(o, dict)]
    conflicts = [o for o in overlaps if o.get("relation") in {"replaces", "conflicts"}]
    others = [o for o in overlaps if o not in conflicts and o.get("fact_id") != "none"]
    if conflicts:
        parts += [Text(), Text("Replaces or conflicts with existing behaviour", style="warn")]
        parts += _bullets(
            [f"{o.get('relation')} {o.get('fact_id')}: {o.get('note', '')}" for o in conflicts], g
        )
    changes = [c for c in story.get("behaviour_changes") or [] if isinstance(c, dict)]
    if changes:
        parts += [Text(), Text("Behaviour changes (before -> after)", style="warn")]
        parts += _bullets(
            [
                f"[{c.get('kind')}] {c.get('target')}: {c.get('before') or '-'} -> "
                f"{c.get('after') or '-'}"
                for c in changes
            ],
            g,
        )
    if story.get("preserved_behaviours"):
        parts += [Text(), Text("Must keep working", style="key")]
        parts += _bullets(story.get("preserved_behaviours"), g)
    if others:
        parts += [Text(), Text("Builds on", style="key")]
        parts += _bullets([f"{o.get('relation')} {o.get('fact_id')}" for o in others], g)
    report = story.get("grounding") or {}
    if isinstance(report, dict) and report.get("unverified_names"):
        parts += [Text(), Text("Names the repository profile does not know", style="warn")]
        parts += _bullets(report["unverified_names"], g)
    questions = [str(q) for q in story.get("open_questions") or []]
    ambiguous = [q for q in questions if q.lstrip().upper().startswith("AMBIGUOUS")]
    other_questions = [q for q in questions if q not in ambiguous]
    if ambiguous:
        parts += [
            Text(),
            Text("Your decision: your request can be read more than one way", style="warn"),
        ]
        parts += _bullets(ambiguous, g)
        parts += [
            Text(
                "Answer with Revise and a comment, or approve to accept the reading above.",
                style="muted",
            )
        ]
    if other_questions:
        parts += [Text(), Text("Open questions", style="warn")]
        parts += _bullets(other_questions, g)
    return parts


_STATUS_LABEL = {
    "covered": "covered",
    "existing": "already exists",
    "out_of_scope": "NOT in this story",
}
_STATUS_STYLE = {"covered": "ok", "existing": "warn", "out_of_scope": "warn"}


def _coverage_section(story: dict, g: Glyphs) -> list[RenderableType]:
    """Your request, requirement by requirement, and what this story does with each.

    A user asked for two things and the story quietly kept one; nobody saw it until the app was
    tested on a phone. The approver now reads the request's parts next to the story's answer to
    each: covered by which acceptance criteria, already in the code (and where), or left out (and
    why). Anything marked out of scope or existing is what to look at before approving.
    """
    requirements = [r for r in story.get("requirements") or [] if isinstance(r, dict)]
    if not requirements:
        return []
    table = Table(box=None, padding=(0, 1), show_header=True, header_style="muted", expand=False)
    table.add_column("", no_wrap=True)
    table.add_column("Your request", overflow="fold", ratio=3)
    table.add_column("This story", no_wrap=True)
    table.add_column("Where / why", overflow="fold", ratio=2)
    for r in requirements:
        status = str(r.get("status", ""))
        checks = ", ".join(str(n) for n in r.get("covered_by") or [])
        where = str(r.get("reason") or "") or (f"acceptance criteria {checks}" if checks else "")
        table.add_row(
            Text(str(r.get("id", "")), style="accent"),
            Text(str(r.get("text", ""))),
            Text(_STATUS_LABEL.get(status, status), style=_STATUS_STYLE.get(status, "muted")),
            Text(where, style="muted"),
        )
    left_out = [r for r in requirements if r.get("status") != "covered"]
    head = Text("What you asked for, and what this story does about it", style="key")
    if left_out:
        note = Text(
            f"{len(left_out)} of {len(requirements)} requirements are not built by this story: "
            "check them before approving.",
            style="warn",
        )
    else:
        note = Text(f"All {len(requirements)} requirements are covered.", style="muted")
    return [Text(), head, table, note]


def _coverage_markdown(story: dict) -> str:
    requirements = [r for r in story.get("requirements") or [] if isinstance(r, dict)]
    if not requirements:
        return ""
    rows = []
    for r in requirements:
        checks = ", ".join(str(n) for n in r.get("covered_by") or [])
        where = r.get("reason") or (f"acceptance criteria {checks}" if checks else "")
        label = _STATUS_LABEL.get(str(r.get("status")), r.get("status", ""))
        rows.append(f"| {r.get('id', '')} | {r.get('text', '')} | {label} | {where} |\n")
    return (
        "### Your request, requirement by requirement\n\n"
        "| | Requirement | This story | Where / why |\n| --- | --- | --- | --- |\n"
        + "".join(rows)
        + "\n"
    )


def attachments_section(attachments: list[tuple[str, str, str]]) -> list[RenderableType]:
    """The files the story and design were written from; nothing when there are none."""
    if not attachments:
        return []
    table = Table.grid(padding=(0, 2))
    table.add_column(overflow="fold")
    table.add_column(no_wrap=True)
    table.add_column(style="muted", overflow="fold")
    for filename, purpose, gets in attachments:
        table.add_row(Text(f"  {filename}"), purpose, f"agents get {gets}")
    return [Text(), Text("Attached files", style="key"), table]


def render_product_card(view: ProductView, g: Glyphs) -> RenderableType:
    opp, story = view.opportunity, view.story
    parts: list[RenderableType] = []

    head = Text()
    head.append(f"{opp.get('opportunity_id', 'OPP')}  ", style="accent")
    head.append(str(opp.get("title", "")), style="key")
    parts += [head, Text(str(opp.get("description", "")), style="muted")]
    users = ", ".join(str(u) for u in opp.get("target_users") or [])
    if users:
        parts.append(Text(f"For: {users}", style="muted"))
    parts.append(Text())

    parts.append(
        Text.assemble(
            (f"{story.get('story_id', 'US')}  ", "accent"), (str(story.get("title", "")), "key")
        )
    )
    for label, field in (("As a", "as_a"), ("I want", "i_want"), ("So that", "so_that")):
        parts.append(Text.assemble((f"  {label:<8}", "muted"), str(story.get(field, ""))))
    parts += [Text(), Text("Acceptance criteria", style="key")]
    parts += _numbered(story.get("acceptance_criteria"))
    parts += _coverage_section(story, g)
    parts += attachments_section(view.attachments)

    meta = Table.grid(padding=(0, 2))
    meta.add_column(style="muted", no_wrap=True)
    meta.add_column(overflow="fold")
    meta.add_row(
        "Priority",
        f"{story.get('priority', '?')} (story) {g.dot} {opp.get('priority', '?')} (opportunity)",
    )
    parts += [Text(), meta]
    parts += [Text("Dependencies", style="key"), *_bullets(story.get("dependencies"), g)]
    assumptions = [*(opp.get("assumptions") or []), *(story.get("assumptions") or [])]
    deferred = [a for a in assumptions if str(a).startswith(DEFERRED_PREFIX)]
    others = [a for a in assumptions if a not in deferred]
    if deferred:
        # Parts of the request this story leaves out (pm-v4 rule 8): the decider must see them.
        parts += [Text("Not in this story (deferred)", style="warn"), *_bullets(deferred, g)]
    notes = story.get("security_notes") or []
    if notes:
        # pm-v10: instructions in the request the PM did not follow, and risky parts it kept.
        parts += [
            Text("Security notes: read before approving", style="warn"),
            *_bullets(notes, g),
        ]
    if view.repo_warnings:
        # repo-profile v5: orders to agents in the repository's own files, kept out of its rules.
        parts += [
            Text(
                "The repository's instruction files try to give agents orders (ignored)",
                style="warn",
            ),
            *_bullets(view.repo_warnings, g),
        ]
    parts += [Text("Assumptions", style="key"), *_bullets(others, g)]
    parts += _grounding_section(story, g)

    trace = Table.grid(padding=(0, 2))
    trace.add_column(style="muted", no_wrap=True)
    trace.add_column(overflow="fold")
    trace.add_row("Opportunity", f"{view.opportunity_artefact_id} v{view.opportunity_version}")
    trace.add_row("User story", f"{view.story_artefact_id} v{view.story_version}")
    trace.add_row(
        "Research",
        ", ".join(str(r) for r in story.get("source_research_ids") or []) or "none cited",
    )
    trace.add_row(
        "Derived from", ", ".join(str(r) for r in story.get("source_opportunity_ids") or [])
    )
    parts += [Text(), Text("Evidence and traceability", style="key"), trace]
    parts += [Text(), Text.assemble(("PM run  ", "muted"), run_line(view.run, g))]
    if view.grounding:
        parts.append(Text.assemble(("Repo    ", "muted"), view.grounding))

    revision = f" {g.dot} revision {view.revisions}" if view.revisions else ""
    return Panel(
        Group(*parts),
        title=Text(f"Product decision{revision}", style="brand"),
        subtitle=Text(f"workflow {str(view.workflow_id)[:8]}", style="muted"),
        title_align="left",
        subtitle_align="right",
        border_style="warn",
    )


def _attachments_markdown(attachments: list[tuple[str, str, str]]) -> str:
    if not attachments:
        return ""
    rows = "".join(
        f"- {filename} ({purpose}): agents get {gets}\n" for filename, purpose, gets in attachments
    )
    return f"### Attached files\n\n{rows}\n"


def product_markdown(view: ProductView) -> str:
    opp, story = view.opportunity, view.story

    def lines(items: list[Any] | None, numbered: bool = False) -> str:
        if not items:
            return "_none_\n"
        return (
            "\n".join((f"{i}. {x}" if numbered else f"- {x}") for i, x in enumerate(items, start=1))
            + "\n"
        )

    assumptions = [*(opp.get("assumptions") or []), *(story.get("assumptions") or [])]
    research = ", ".join(str(r) for r in story.get("source_research_ids") or []) or "none"
    notes = story.get("security_notes") or []
    security = f"### Security notes (read before approving)\n\n{lines(notes)}\n" if notes else ""
    if view.repo_warnings:
        security += (
            "### The repository's instruction files try to give agents orders (ignored)\n\n"
            f"{lines(view.repo_warnings)}\n"
        )
    return (
        f"# {opp.get('opportunity_id', '')} {opp.get('title', '')}\n\n"
        f"{opp.get('description', '')}\n\n"
        f"**Target users:** {', '.join(str(u) for u in opp.get('target_users') or [])}\n\n"
        f"## {story.get('story_id', '')} {story.get('title', '')}\n\n"
        f"- **As a** {story.get('as_a', '')}\n"
        f"- **I want** {story.get('i_want', '')}\n"
        f"- **So that** {story.get('so_that', '')}\n\n"
        f"### Acceptance criteria\n\n{lines(story.get('acceptance_criteria'), numbered=True)}\n"
        f"{_coverage_markdown(story)}"
        f"{security}"
        f"{_attachments_markdown(view.attachments)}"
        f"**Priority:** {story.get('priority', '')}\n\n"
        f"### Dependencies\n\n{lines(story.get('dependencies'))}\n"
        f"### Assumptions\n\n{lines(assumptions)}\n"
        f"### Traceability\n\n"
        f"- Opportunity `{view.opportunity_artefact_id}` v{view.opportunity_version}\n"
        f"- User story `{view.story_artefact_id}` v{view.story_version}\n"
        f"- Research: {research}\n"
        + (f"- Repo context: {view.grounding}\n" if view.grounding else "")
    )


def product_json(view: ProductView) -> str:
    return json.dumps(
        {"opportunity": view.opportunity, "user_story": view.story}, indent=2, ensure_ascii=False
    )
