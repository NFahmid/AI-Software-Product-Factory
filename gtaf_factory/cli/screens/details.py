"""Workflow Action Hub: overview, changes, failure report, trace, pipeline, evaluation & feedback.

Stays on screen until the person leaves it. Progressive disclosure keeps the overview compact and
scannable while placing every workflow action one keypress away.
"""

from __future__ import annotations

import uuid

from rich.table import Table

from gtaf_factory.cli.changes import ChangeSet
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.control import OpenWorkflow
from gtaf_factory.cli.format import usd
from gtaf_factory.cli.product import profile_usage_line
from gtaf_factory.cli.queries import is_continuable
from gtaf_factory.cli.screens.changes import latest_changes, show_changes
from gtaf_factory.cli.screens.delete_workflow import confirm_and_delete
from gtaf_factory.cli.screens.failure import load_report, show_failure
from gtaf_factory.cli.screens.trace import show_trace, trace_screen
from gtaf_factory.cli.ui.changes import plural, summary_line
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back, workflow_label, workflow_screen
from gtaf_factory.cli.ui.summary import render_workflow_summary
from gtaf_factory.cli.ui.theme import state_badge
from gtaf_factory.cli.viewer import open_workflow_viewer, viewer_available
from gtaf_factory.orchestrator.costs import CostSummaryService, WorkflowCost
from gtaf_factory.orchestrator.workflows.service import WorkflowService

BACK_TO_LIST = "list"
BACK_HOME = "home"


def _cost_headline(cost: WorkflowCost, ctx: CliContext) -> str:
    if not cost.agents:
        return "no agent runs yet"
    total = usd(cost.total_cost_usd) if cost.has_cost else "cost not reported"
    if cost.has_cost and not cost.complete:
        total = f"{ctx.glyphs.at_least} {total}"
    runs = f"{cost.run_count} run{'s' if cost.run_count != 1 else ''}"
    return f"{total} ({runs})"


def _cost_breakdown_screen(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    begin_screen(ctx, workflow_label(ctx, workflow_id), "Cost breakdown")
    with ctx.session() as db:
        cost = CostSummaryService(db).for_workflow(workflow_id)
    ctx.console.print(render_workflow_summary(cost, ctx.glyphs))
    wait_back(ctx, "Back")


def _evaluation_screen(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    from gtaf_factory.cli.self_improve_ui import (
        run_evaluation_now,
        show_evaluation_for_workflow,
    )
    from gtaf_factory.database.models.artefact import ArtefactType
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    begin_screen(ctx, workflow_label(ctx, workflow_id), "Evaluation")
    with ctx.session() as db:
        has_eval = any(
            a.type is ArtefactType.EVALUATION_REPORT
            for a in ArtefactService(db).get_for_workflow(workflow_id)
        )
    if has_eval:
        show_evaluation_for_workflow(ctx, workflow_id)
    else:
        ctx.console.print(
            "No post-workflow evaluation has been recorded for this workflow yet.",
            style="muted",
        )
    if not ctx.prompter.interactive:
        return
    options = [
        Option("run", "Run evaluation now", "queue and execute judge evaluation in foreground"),
        Option("back", "Back"),
    ]
    try:
        choice = ctx.prompter.select("", options, default=1)
    except KeyboardInterrupt:
        return
    if choice == "run":
        run_evaluation_now(ctx, workflow_id)
        wait_back(ctx, "Back")


def render_details(
    ctx: CliContext, workflow_id: uuid.UUID, *, compact: bool = False
) -> ChangeSet | None:
    """Print the workflow's overview; returns its latest change set (None: nothing changed yet)."""
    with ctx.session() as db:
        detail = WorkflowService(db).get_workflow(workflow_id, policy=ctx.policy_factory())
        cost = CostSummaryService(db).for_workflow(workflow_id)
        repo_context = profile_usage_line(db, workflow_id)
    wf = detail.workflow
    table = Table.grid(padding=(0, 2))
    table.add_column(style="muted", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("Workflow", f"{wf.workflow_id}  {wf.name}")
    state_line = state_badge(wf.current_state, ctx.glyphs)
    state_line.append(f"  ({wf.current_state.value})", style="muted")
    table.add_row("State", state_line)
    limit = detail.iteration_limit
    if limit is not None:
        table.add_row(
            "Correction loop",
            f"{limit.iteration_count} sent back of {limit.allowed_iterations} allowed"
            + (" (limit reached)" if limit.limit_reached else ""),
        )
    if repo_context is not None:
        table.add_row("Repo context", repo_context)
    table.add_row("Spend", _cost_headline(cost, ctx))
    table.add_row(
        "Timestamps",
        f"created {wf.created_at.astimezone().strftime('%Y-%m-%d %H:%M')}  {ctx.glyphs.dot}  "
        f"updated {wf.updated_at.astimezone().strftime('%Y-%m-%d %H:%M')}",
    )
    ctx.console.print(table)
    changes = latest_changes(ctx, workflow_id)
    if changes is not None:
        short = str(workflow_id)[:8]
        ctx.console.print(summary_line(changes, ctx.glyphs, hint=f"/changes {short} to review"))
    if not compact:
        ctx.console.print(render_workflow_summary(cost, ctx.glyphs))
        show_trace(ctx, workflow_id)
    return changes


def details_screen(ctx: CliContext, workflow_id: uuid.UUID) -> str:
    """The workflow's Action Hub. Returns ``"list"`` (back to the list) or ``"home"`` (main menu).

    Raises ``OpenWorkflow`` when the person chooses to continue the workflow.
    """
    ctx.current_workflow = workflow_id
    while True:
        with ctx.session() as db:
            wf = WorkflowService(db).get_workflow(workflow_id, policy=ctx.policy_factory()).workflow
            can_continue = is_continuable(db, workflow_id)
        workflow_screen(ctx, workflow_id, wf.current_state)
        interactive = ctx.prompter.interactive
        changes = render_details(ctx, workflow_id, compact=interactive)
        if not interactive:
            return BACK_TO_LIST

        has_failure = load_report(ctx, workflow_id) is not None
        options: list[Option] = []
        if can_continue:
            options.append(
                Option(
                    "continue",
                    "Continue this workflow",
                    "from where it stopped",
                    section="ACTIONS",
                )
            )
        if has_failure:
            options.append(
                Option(
                    "failure",
                    "Why it failed (failure report)",
                    "expected vs actual, traceback & next steps",
                    section="ACTIONS",
                    badge="✗ failed",
                    badge_style="fg:ansired bold",
                )
            )
        if changes is not None:
            options.append(
                Option(
                    "changes",
                    "View the changed files",
                    f"{plural(len(changes.files), 'file')} +{changes.additions} -{changes.deletions}",
                    section="ACTIONS",
                )
            )
        if changes is not None and viewer_available(ctx):
            options.append(
                Option(
                    "viewer",
                    "Open in the review viewer",
                    "side by side, in your browser",
                    section="ACTIONS",
                )
            )

        options += [
            Option(
                "trace",
                "Traceability chain",
                "requirement → story → design → iterations → MR",
                section="INSPECT & QUALITY",
            ),
            Option(
                "cost",
                "Cost & token breakdown",
                "per agent stage, model and iteration",
                section="INSPECT & QUALITY",
            ),
            Option(
                "pipeline",
                "Project GitLab CI pipeline",
                "target repository pipeline jobs for this branch",
                section="INSPECT & QUALITY",
            ),
            Option(
                "evaluate",
                "Post-workflow evaluation",
                "view judge report or run evaluation now",
                section="INSPECT & QUALITY",
            ),
            Option(
                "feedback",
                "Record human review feedback",
                "log merge verdict, score & escaped defects",
                section="INSPECT & QUALITY",
            ),
            Option(
                "mr",
                "Merge request review",
                "review comments, commits by people, answer them",
                section="INSPECT & QUALITY",
            ),
            Option(
                "clickup",
                "Sync to ClickUp",
                "create or update this workflow's ClickUp task",
                section="INSPECT & QUALITY",
            ),
            Option(
                "delete",
                "Delete this workflow",
                "remove permanently (requires typing short ID)",
                section="NAVIGATION",
            ),
            Option(BACK_TO_LIST, "Back to the workflow list", section="NAVIGATION"),
            Option(BACK_HOME, "Main menu", section="NAVIGATION"),
        ]
        default = next(i for i, o in enumerate(options) if o.key == BACK_TO_LIST)
        try:
            choice = ctx.prompter.select("", options, default=default)
        except KeyboardInterrupt:
            return BACK_TO_LIST
        if choice == "continue":
            raise OpenWorkflow(workflow_id)
        if choice == "failure":
            show_failure(ctx, workflow_id)
        elif choice == "changes":
            show_changes(ctx, workflow_id)
        elif choice == "viewer":
            open_workflow_viewer(ctx, workflow_id)
        elif choice == "trace":
            trace_screen(ctx, workflow_id)
        elif choice == "cost":
            _cost_breakdown_screen(ctx, workflow_id)
        elif choice == "pipeline":
            from gtaf_factory.cli.screens.quality_hub import pipeline_screen

            pipeline_screen(ctx, workflow_id)
        elif choice == "evaluate":
            _evaluation_screen(ctx, workflow_id)
        elif choice == "feedback":
            from gtaf_factory.cli.screens.quality_hub import feedback_screen

            feedback_screen(ctx, workflow_id)
        elif choice == "mr":
            from gtaf_factory.cli.screens.mr_review import mr_screen

            mr_screen(ctx, workflow_id)
        elif choice == "clickup":
            from gtaf_factory.cli.screens.ops import sync_single_clickup

            sync_single_clickup(ctx, workflow_id)
        elif choice == "delete":
            if confirm_and_delete(ctx, workflow_id):
                wait_back(ctx, "Back to the workflow list")
                return BACK_TO_LIST
        elif choice.startswith("/"):
            run_command(ctx, choice)
        else:
            return choice
