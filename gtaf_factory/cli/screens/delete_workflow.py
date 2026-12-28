"""Delete a workflow: choose one, see what goes and what stays, and confirm by typing its id.

A deleted workflow cannot be brought back, and its audit trail goes with it, so the screen is
careful in three ways: it shows exactly what will be removed (and what will not: the GitLab branch
and Draft MR, repository profiles, local copy folders), it asks one more question when the workflow
may still be running in another window, and it only deletes when the short id is typed out in full.
Enter, Ctrl+C or a wrong id leaves everything as it was.
"""

from __future__ import annotations

import uuid

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.text import Text

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.format import duration, usd
from gtaf_factory.cli.screens.workflows import pick_workflow
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.text_safety import display_safe
from gtaf_factory.orchestrator.workflows.deletion import (
    OWNED,
    DeletionPlan,
    WorkflowMayStillBeRunningError,
    WorkflowNotFoundError,
    delete_workflow,
    plan_deletion,
)

NAME_CHARS = 70


def delete_workflow_screen(ctx: CliContext) -> None:
    """The list of workflows; choosing one goes to its confirmation, then back to the list."""
    while True:
        workflow_id = pick_workflow(ctx, "Delete a workflow", include_terminal=True)
        if workflow_id is None:
            return
        confirm_and_delete(ctx, workflow_id)
        wait_back(ctx, "Back to the list")


def _lines(plan: DeletionPlan, ctx: CliContext) -> list[RenderableType]:
    name = " ".join(display_safe(plan.name).split())
    if len(name) > NAME_CHARS:
        name = name[: NAME_CHARS - 3].rstrip() + "..."
    ago = duration(plan.seconds_since_activity)
    lines: list[RenderableType] = [
        Text(name, style="bold"),
        Text(f"State {plan.state.value} {ctx.glyphs.dot} last activity {ago} ago", style="muted"),
        Text(""),
        Text("This is deleted for good:", style="warn"),
    ]
    owned = [(plan.counts[key], label) for key, label in OWNED if plan.counts.get(key)]
    lines += [Text(f"  {count:>4}  {label}") for count, label in owned] or [Text("  nothing else")]
    if plan.spend_usd is not None:
        lines.append(
            Text(f"  Its agent runs cost {usd(plan.spend_usd)}; that leaves the cost report.")
        )
    lines += [Text(""), Text("This stays:", style="ok")]
    if plan.branch:
        lines.append(Text(f"  The GitLab branch {display_safe(plan.branch)} (close it in GitLab)"))
    if plan.merge_request_iid is not None:
        where = f" {display_safe(plan.merge_request_url)}" if plan.merge_request_url else ""
        lines.append(Text(f"  The Draft merge request !{plan.merge_request_iid}{where}"))
    if plan.counts.get("local_copy_versions"):
        lines.append(Text("  The folders of its local copy (remove them under Local copies)"))
    lines.append(Text("  Repository profiles (they are shared by commit) and other workflows"))
    lines += [Text(""), Text("There is no undo.", style="warn")]
    return lines


def confirm_and_delete(ctx: CliContext, workflow_id: uuid.UUID) -> bool:
    """Show the plan and delete when the person confirms. True: the workflow was deleted."""
    short = str(workflow_id)[:8]
    begin_screen(ctx, "Delete a workflow", f"Workflow {short}")
    try:
        with ctx.session() as db:
            plan = plan_deletion(db, workflow_id)
    except WorkflowNotFoundError:
        ctx.console.print(f"Workflow {short} no longer exists.", style="warn", markup=False)
        return False

    ctx.console.print(
        Panel(
            Group(*_lines(plan, ctx)),
            title=Text(f"Delete workflow {short}?", style="brand"),
            title_align="left",
            border_style="warn",
        )
    )

    force = False
    if plan.may_still_be_running:
        ctx.console.print(
            f"It is recorded as {plan.state.value} and was active "
            f"{duration(plan.seconds_since_activity)} ago. If the window that runs it is still "
            "open, deleting it makes that run fail.",
            style="warn",
            markup=False,
        )
        try:
            really_dead = ctx.prompter.confirm("Is it really not running any more?", default=False)
        except KeyboardInterrupt:
            really_dead = False
        if not really_dead:
            ctx.console.print("Not deleted.", style="muted", markup=False)
            return False
        force = True

    if plan.evaluation_running:
        ctx.console.print(
            "Its self-improvement evaluation is running now. Deleting the workflow makes that "
            "evaluation fail, and what it has spent is wasted. Waiting until it has finished "
            "avoids this.",
            style="warn",
            markup=False,
        )
        try:
            anyway = ctx.prompter.confirm("Delete it while it is being evaluated?", default=False)
        except KeyboardInterrupt:
            anyway = False
        if not anyway:
            ctx.console.print("Not deleted.", style="muted", markup=False)
            return False
        force = True

    try:
        typed = ctx.prompter.text(
            f"Type {short} to delete this workflow for good, or press Enter to cancel",
            commands=False,
        )
    except KeyboardInterrupt:
        typed = ""
    typed = typed.strip().lower()
    if typed != short.lower():
        reason = "That is not the id, so nothing was deleted." if typed else "Not deleted."
        ctx.console.print(reason, style="muted", markup=False)
        return False

    try:
        with ctx.session() as db:
            result = delete_workflow(db, workflow_id, actor=ctx.actor.actor_id, force=force)
            db.commit()
    except WorkflowNotFoundError:
        ctx.console.print(f"Workflow {short} no longer exists.", style="warn", markup=False)
        return False
    except WorkflowMayStillBeRunningError as exc:
        ctx.console.print(f"Not deleted: {exc}.", style="warn", markup=False)
        return False

    removed = ", ".join(f"{n} {label}" for (key, label) in OWNED if (n := result.counts.get(key)))
    ctx.console.print(
        f"{ctx.glyphs.ok} Deleted workflow {short}" + (f": {removed}." if removed else "."),
        style="ok",
        markup=False,
    )
    ctx.console.print(
        "The deletion is written to the factory's log. Its GitLab branch and merge request, if "
        "any, are still in GitLab.",
        style="muted",
        markup=False,
    )
    return True


__all__ = ["confirm_and_delete", "delete_workflow_screen"]
