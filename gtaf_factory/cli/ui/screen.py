"""Screens: a clean start, a breadcrumb that says where you are, and a way back.

Moving to another screen clears the terminal (``CliContext.clear_screen``) and prints a one-line
breadcrumb such as ``Home › Workflow 11ff9f52 ReadTrack...``. A screen stays until the person
chooses to leave it (``wait_back``); the screen they return to redraws itself clean. Output that
belongs to what the person is doing right now (a workflow's own run, the card they are deciding on)
is not cleared while they are in it.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from rich.console import RenderableType
from rich.rule import Rule
from rich.text import Text

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.tracker import PipelineTracker
from gtaf_factory.database.models.workflow import Workflow, WorkflowState

if TYPE_CHECKING:
    from gtaf_factory.cli.context import CliContext

TITLE_CHARS = 48


def breadcrumb(ctx: CliContext, *parts: str) -> RenderableType:
    sep = f" {ctx.glyphs.crumb} "
    label = Text.assemble(("◆ ", "accent"), (sep.join(parts), "brand"))
    return Rule(label, align="left", style="muted")


def begin_screen(ctx: CliContext, *parts: str) -> None:
    """Clear the terminal and show where we are: ``Home › part › part``."""
    ctx.clear_screen()
    ctx.console.print(breadcrumb(ctx, "Home", *parts))


def workflow_label(ctx: CliContext, workflow_id: uuid.UUID) -> str:
    """``Workflow 11ff9f52 ReadTrack users can...`` for the breadcrumb."""
    with ctx.session() as db:
        workflow = db.get(Workflow, workflow_id)
        name = " ".join((workflow.name if workflow else "").split())
    if len(name) > TITLE_CHARS:
        name = name[: TITLE_CHARS - 3].rstrip() + "..."
    return f"Workflow {str(workflow_id)[:8]} {name}".rstrip()


def workflow_screen(
    ctx: CliContext,
    workflow_id: uuid.UUID,
    state: WorkflowState | None = None,
    *parts: str,
) -> None:
    """Begin a screen about one workflow; with ``state``, also where it is in the pipeline."""
    begin_screen(ctx, workflow_label(ctx, workflow_id), *parts)
    if state is not None:
        tracker = PipelineTracker(ctx.glyphs)
        tracker.sync(state)
        ctx.console.print(tracker.render())


def wait_back(ctx: CliContext, label: str = "Back to the main menu") -> None:
    """Keep the screen until the person chooses to leave it (Enter, Esc, or Ctrl+C goes back).

    Without a terminal (``--plain``, a pipe) there is nothing to wait for: the screen is plain
    output, and the next prompt is the caller's.
    """
    if not ctx.prompter.interactive:
        return
    try:
        choice = ctx.prompter.select("", [Option("back", label)])
    except KeyboardInterrupt:
        return
    if choice.startswith("/"):
        run_command(ctx, choice)
