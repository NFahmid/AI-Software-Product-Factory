"""The home screen and the main interactive loop.

Home displays a compact minimalist status strip and a grouped menu covering every factory
capability: workflows, repositories/local copies/stacks, quality/evaluations/self-improvement,
toggles/settings, and system/setup/integrations.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from gtaf_factory.cli.commands import COMMANDS, SCREEN_COMMANDS, run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.control import OpenWorkflow, QuitApp
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.info import collect_startup_info
from gtaf_factory.cli.queries import active_workflows, waiting_counts
from gtaf_factory.cli.screens.automation import automation_enabled, automation_screen
from gtaf_factory.cli.screens.details import details_screen
from gtaf_factory.cli.screens.info import settings_menu
from gtaf_factory.cli.screens.new_workflow import new_workflow
from gtaf_factory.cli.screens.repos import quick_switch_repo
from gtaf_factory.cli.screens.workflows import workflows_hub
from gtaf_factory.cli.screens.workspace_hub import workspace_hub_screen
from gtaf_factory.cli.ui.header import render_home_header
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.database.models.workflow import WorkflowState

HOME_HINT = "↑↓ navigate · Enter open · r switch repo · c continue waiting · / palette · ? help"
HOME_HINT_ASCII = "up/down navigate - Enter open - r switch repo - c continue - / commands - ? help"


def _badges(ctx: CliContext) -> tuple[str, str, int]:
    """Return ``(workflow_badge, workflow_badge_style, queued_findings)`` without failing on DB."""
    if not ctx.db_check():
        return "", "", 0
    try:
        with ctx.session() as db:
            waiting = waiting_counts(db, ctx.repo_scope)
            action_needed = (
                waiting.get(WorkflowState.AWAITING_PRODUCT_APPROVAL, 0)
                + waiting.get(WorkflowState.HUMAN_INTERVENTION_REQUIRED, 0)
                + waiting.get(WorkflowState.AWAITING_CHANGE_APPROVAL, 0)
            )
            active_count = len(active_workflows(db, limit=20, target=ctx.repo_scope))
            queued = (
                db.scalar(
                    select(func.count())
                    .select_from(SelfImproveFinding)
                    .where(SelfImproveFinding.status == "QUEUED")
                )
                or 0
            )
    except Exception:  # noqa: BLE001 - badges degrade gracefully
        return "", "", 0
    if action_needed:
        return f"● {action_needed} waiting", "fg:ansiyellow bold", int(queued)
    if active_count:
        return f"{active_count} active", "fg:ansicyan", int(queued)
    return "", "", int(queued)


def _next_waiting_workflow(ctx: CliContext) -> uuid.UUID | None:
    """Most recently updated workflow waiting on human decision (for the ``c`` shortcut)."""
    if not ctx.db_check():
        return None
    try:
        with ctx.session() as db:
            rows = active_workflows(db, limit=20, target=ctx.repo_scope)
    except Exception:  # noqa: BLE001
        return None
    priority_states = {
        WorkflowState.AWAITING_PRODUCT_APPROVAL,
        WorkflowState.HUMAN_INTERVENTION_REQUIRED,
        WorkflowState.AWAITING_CHANGE_APPROVAL,
    }
    if ctx.design_approval:
        priority_states.add(WorkflowState.DESIGN_COMPLETE)
    for row in rows:
        if row.state in priority_states:
            return row.workflow_id
    return rows[0].workflow_id if rows else None


def main_options(ctx: CliContext) -> list[Option]:
    """Grouped minimalist Home menu."""
    wf_badge, wf_style, queued_findings = _badges(ctx)
    qual_badge = f"● {queued_findings} queued" if queued_findings else ""
    push_badge = "● live push" if ctx.options.allow_push else ""
    auto_on = automation_enabled(ctx)
    return [
        Option(
            "new",
            "New workflow",
            "describe a problem or @file; attach mockups & set run options",
            section="BUILD",
        ),
        Option(
            "workflows",
            "Workflows",
            "resume, inspect changes, failure report, trace, pipeline & feedback",
            section="BUILD",
            badge=wf_badge,
            badge_style=wf_style,
        ),
        Option(
            "workspace",
            "Workspace & stacks",
            "repositories & credentials, local copies, live app & tech stacks",
            section="WORKSPACE & QUALITY",
        ),
        Option(
            "quality",
            "Quality & self-improve",
            "evaluations, self-improve findings queue, quality audit & feedback",
            section="WORKSPACE & QUALITY",
            badge=qual_badge,
            badge_style="fg:ansiyellow bold",
        ),
        Option(
            "settings",
            "Toggles & settings",
            "flip feature switches, push mode, design gate, models & keys",
            section="SYSTEM",
            badge=push_badge,
            badge_style="fg:ansigreen bold",
        ),
        Option(
            "system",
            "System & integrations",
            "environment doctor, remote PC bridge, spend report & ClickUp",
            section="SYSTEM",
        ),
        Option(
            "automation",
            "Full automation",
            "take ClickUp backlog tasks to Draft MRs by itself; switch, log & limits",
            section="SYSTEM",
            badge="● ON" if auto_on else "off",
            badge_style="fg:ansigreen bold" if auto_on else "fg:ansibrightblack",
        ),
        Option("quit", "Quit", section="SYSTEM"),
    ]


__all__ = ["COMMANDS", "main_options", "run_main_menu", "show_home", "toggle_design_approval"]


def _self_improve_enabled() -> bool:
    try:
        from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings

        return bool(load_self_improve_settings().self_improve_enabled)
    except Exception:  # noqa: BLE001
        return False


def show_home(ctx: CliContext) -> None:
    """Clear the terminal and draw the minimalist status header above the menu."""
    ctx.clear_screen()
    if ctx.plain:
        info = collect_startup_info(ctx)
    else:
        with ctx.console.status("Loading factory status...", spinner="dots"):
            info = collect_startup_info(ctx)
    ctx.console.print(
        render_home_header(
            info,
            ctx.glyphs,
            design_approval=ctx.design_approval,
            auto_setup=bool(ctx.settings.environment_auto_setup),
            local_copies_on=ctx.local_copies is not None,
            self_improve_on=_self_improve_enabled(),
            live_preview_on=bool(ctx.settings.local_preview_app_enabled),
            automation_on=automation_enabled(ctx),
        )
    )
    from gtaf_factory.cli.self_improve_ui import show_evaluation_queue_line

    show_evaluation_queue_line(ctx)
    from gtaf_factory.cli.screens.mr_review import show_mr_home_line

    show_mr_home_line(ctx)


def toggle_design_approval(ctx: CliContext) -> None:
    """Flip the design gate and say what it now does. Saved in user config."""
    enabled = not ctx.design_approval
    ctx.set_design_approval(enabled)
    if enabled:
        ctx.console.print(
            "Design approval is ON. After the Design agent answers, the workflow stops and shows "
            "you the whole design; you approve it, ask for a revision with your comment, or "
            "reject it (which ends the workflow) before implementation starts.",
            style="ok",
            markup=False,
        )
    else:
        ctx.console.print(
            "Design approval is off. The design is shown, and the workflow goes straight on to "
            "implementation.",
            style="muted",
            markup=False,
        )


def _run_workflow(ctx: CliContext, driver: WorkflowDriver, workflow_id: uuid.UUID) -> None:
    """Drive a workflow, then keep its result on screen until the person chooses what next."""
    driver.drive(workflow_id)
    if not ctx.prompter.interactive:
        return
    options = [
        Option("home", "Back to the main menu"),
        Option("details", "Open workflow hub (changes, trace, pipeline, feedback)"),
    ]
    try:
        choice = ctx.prompter.select("What next?", options)
    except KeyboardInterrupt:
        return
    if choice == "details":
        details_screen(ctx, workflow_id)
    elif choice.startswith("/"):
        run_command(ctx, choice)


def run_main_menu(ctx: CliContext, *, show_header: bool = True) -> None:
    """Draw home, then loop on the menu. Returns when the person quits."""
    driver = WorkflowDriver(ctx)
    if ctx.prompter.interactive:
        from gtaf_factory.cli.screens.mr_review import start_background_sync

        start_background_sync(ctx)  # the home line shows what a sync stored, never waits for it
    fresh = show_header
    hint = HOME_HINT if ctx.glyphs.ok == "✓" else HOME_HINT_ASCII
    hotkeys = {
        "r": "quick_repo",
        "c": "continue_waiting",
        "s": "/status",
        "?": "/help",
    }
    while True:
        try:
            if fresh:
                show_home(ctx)
                fresh = False
            try:
                choice = ctx.prompter.select(
                    "",
                    main_options(ctx),
                    hotkeys=hotkeys,
                    hint=hint,
                )
            except (KeyboardInterrupt, EOFError):
                raise QuitApp from None
            if choice.startswith("/"):
                run_command(ctx, choice)
                fresh = choice.split()[0].lower() in SCREEN_COMMANDS
                continue
            fresh = True
            if choice == "new":
                workflow_id = new_workflow(ctx)
                if workflow_id is not None:
                    _run_workflow(ctx, driver, workflow_id)
            elif choice == "continue_waiting":
                waiting_id = _next_waiting_workflow(ctx)
                if waiting_id is not None:
                    _run_workflow(ctx, driver, waiting_id)
                else:
                    ctx.console.print("No active workflows waiting right now.", style="muted")
                    fresh = False
            elif choice == "workflows":
                chosen_id = workflows_hub(ctx)
                if chosen_id is not None:
                    _run_workflow(ctx, driver, chosen_id)
            elif choice == "workspace":
                workspace_hub_screen(ctx)
            elif choice == "quality":
                from gtaf_factory.cli.screens.quality_hub import quality_hub_screen

                quality_hub_screen(ctx)
            elif choice == "settings":
                settings_menu(ctx)
            elif choice == "automation":
                automation_screen(ctx)
            elif choice == "system":
                from gtaf_factory.cli.screens.ops import system_hub_screen

                system_hub_screen(ctx)
            elif choice == "quick_repo":
                quick_switch_repo(ctx)
            elif choice == "design_approval":
                toggle_design_approval(ctx)
                fresh = False
            elif choice == "quit":
                raise QuitApp
        except OpenWorkflow as opened:
            _run_workflow(ctx, driver, opened.workflow_id)
            fresh = True
        except QuitApp:
            ctx.console.print("Goodbye.", style="muted")
            return
        except EOFError:
            return
        except Exception as exc:  # noqa: BLE001 - a failed action returns to the menu
            driver.report_error(exc)
            fresh = False
