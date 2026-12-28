"""Workflows: listing, filtering, resuming, and opening the workflow action hub."""

from __future__ import annotations

import uuid

from rich.text import Text

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.control import OpenWorkflow
from gtaf_factory.cli.queries import WorkflowRow, active_workflows
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.tables import render_workflows
from gtaf_factory.cli.ui.theme import state_badge
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.policy_engine import PolicyEngine

FILTERS: tuple[tuple[str, str], ...] = (
    ("all", "All workflows"),
    ("active", "Active & resumable"),
    ("waiting", "Waiting on you"),
    ("failed", "Failed & escalated"),
    ("done", "Draft MR ready"),
)

_WAITING_STATES = frozenset(
    {
        WorkflowState.AWAITING_PRODUCT_APPROVAL,
        WorkflowState.HUMAN_INTERVENTION_REQUIRED,
        WorkflowState.AWAITING_CHANGE_APPROVAL,
        WorkflowState.DESIGN_COMPLETE,
    }
)
_FAILED_STATES = frozenset({WorkflowState.FAILED, WorkflowState.HUMAN_INTERVENTION_REQUIRED})
_DONE_STATES = frozenset(
    {
        WorkflowState.DRAFT_MR_CREATED,
        WorkflowState.AWAITING_HUMAN_REVIEW,
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
    }
)


def _policy(ctx: CliContext) -> PolicyEngine | None:
    """The policy, for the resume limit a failed workflow shows (the list works without it)."""
    try:
        return ctx.policy_factory()
    except Exception:  # noqa: BLE001 - an unreadable policy must not hide the workflows
        return None


def _filtered_rows(ctx: CliContext, mode: str) -> list[WorkflowRow]:
    with ctx.session() as db:
        rows = active_workflows(
            db,
            limit=50,
            include_terminal=(mode != "active"),
            target=ctx.repo_scope,
            policy=_policy(ctx),
        )
    if mode == "waiting":
        return [r for r in rows if r.state in _WAITING_STATES]
    if mode == "failed":
        return [r for r in rows if r.state in _FAILED_STATES]
    if mode == "done":
        return [r for r in rows if r.state in _DONE_STATES]
    return rows


def show_workflows(ctx: CliContext) -> list[WorkflowRow]:
    """Print the workflows in progress (what ``/workflows`` shows, wherever you are)."""
    with ctx.session() as db:
        rows = active_workflows(db, target=ctx.repo_scope, policy=_policy(ctx))
    ctx.console.print(render_workflows(rows, ctx.clock(), ctx.glyphs))
    return rows


def pick_workflow(
    ctx: CliContext, title: str, *, include_terminal: bool = False
) -> uuid.UUID | None:
    """The workflow list as a picker screen. Returns the one chosen, or None when going back."""
    redraw = True
    while True:
        if redraw:
            begin_screen(ctx, title)
        with ctx.session() as db:
            rows = active_workflows(
                db,
                include_terminal=include_terminal,
                target=ctx.repo_scope,
                policy=_policy(ctx),
            )
        if not rows:
            ctx.console.print("No workflows to show.", style="muted")
            wait_back(ctx)
            return None
        if redraw:
            ctx.console.print(render_workflows(rows, ctx.clock(), ctx.glyphs))
        options = [
            Option(
                str(row.workflow_id),
                f"{row.short_id}  {row.snippet}",
                state_badge(row.state, ctx.glyphs).plain,
            )
            for row in rows
        ] + [Option("back", "Back to the main menu")]
        try:
            choice = ctx.prompter.select(
                title, options, default=len(options) - 1, long_numbers=True
            )
        except KeyboardInterrupt:
            return None
        if choice == "back":
            return None
        if choice.startswith("/"):
            run_command(ctx, choice)
            redraw = False
            continue
        return uuid.UUID(choice)


def _pick_filter(ctx: CliContext, current: str) -> str:
    options = [
        Option(
            key,
            label,
            badge="● active" if key == current else "",
            badge_style="fg:ansigreen bold",
        )
        for key, label in FILTERS
    ] + [Option("back", "Cancel")]
    idx = next((i for i, (k, _) in enumerate(FILTERS) if k == current), 0)
    try:
        chosen = ctx.prompter.select("Filter workflows", options, default=idx)
    except KeyboardInterrupt:
        return current
    if chosen in {k for k, _ in FILTERS}:
        return chosen
    return current


def workflows_hub(ctx: CliContext) -> uuid.UUID | None:
    """Unified Workflows Hub: filter, inspect details/changes/failures/pipeline, resume or delete.

    Returns a ``workflow_id`` when the person chooses to continue/drive one, else ``None``.
    """
    from gtaf_factory.cli.screens.delete_workflow import delete_workflow_screen
    from gtaf_factory.cli.screens.details import BACK_HOME, details_screen

    mode = "all"
    redraw = True
    while True:
        filter_label = dict(FILTERS)[mode]
        rows = _filtered_rows(ctx, mode)
        if redraw:
            begin_screen(ctx, "Workflows")
            ctx.console.print(
                Text.assemble(
                    ("Filter: ", "muted"),
                    (filter_label, "key"),
                    ("   (press ", "muted"),
                    ("f", "accent"),
                    (" to change)", "muted"),
                )
            )
            if rows:
                ctx.console.print(render_workflows(rows, ctx.clock(), ctx.glyphs))
            else:
                ctx.console.print(f"No workflows match '{filter_label}'.", style="muted")
        if not ctx.prompter.interactive:
            return None
        redraw = True
        options: list[Option] = [
            Option(
                str(row.workflow_id),
                f"{row.short_id}  {row.snippet}",
                state_badge(row.state, ctx.glyphs).plain,
                section="WORKFLOWS",
            )
            for row in rows
        ]
        options += [
            Option(
                "filter",
                f"Filter: {filter_label}",
                "switch between all, active, waiting, failed or completed",
                section="VIEW & MANAGE",
            ),
            Option(
                "delete",
                "Delete a workflow",
                "remove permanently with ID confirmation",
                section="VIEW & MANAGE",
            ),
            Option("back", "Back to the main menu", section="VIEW & MANAGE"),
        ]
        try:
            choice = ctx.prompter.select(
                "",
                options,
                default=len(options) - 1,
                hotkeys={"f": "filter"},
                hint="↑↓ navigate · Enter open · f filter · Esc back · / command palette",
                long_numbers=True,
            )
        except KeyboardInterrupt:
            return None
        if choice == "back":
            return None
        if choice.startswith("/"):
            run_command(ctx, choice)
            redraw = False
            continue
        if choice == "filter":
            mode = _pick_filter(ctx, mode)
            continue
        if choice == "delete":
            delete_workflow_screen(ctx)
            continue
        workflow_id = uuid.UUID(choice)
        try:
            if details_screen(ctx, workflow_id) == BACK_HOME:
                return None
        except OpenWorkflow as opened:
            return opened.workflow_id
