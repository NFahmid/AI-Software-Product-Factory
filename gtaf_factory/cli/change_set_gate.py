"""The risky-change gate: a person decides a pushed change set before CI runs on it.

``engineering.risky_changes`` flags an engineering run that deletes tests or many files, or
changes install scripts, dependencies or build files; the workflow then waits in
``AWAITING_CHANGE_APPROVAL``. This screen shows what was flagged and records the person's decision
through ``ChangeSetService`` (approve -> CI, reject with a comment -> another engineering run,
cancel). Auto-setup never decides it: there is no setting that approves a change set.
"""

from __future__ import annotations

import uuid

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.gates import GateOutcome
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import workflow_screen
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.workflows.change_set import (
    ChangeSetDecision,
    ChangeSetService,
    PendingChangeSet,
    pending_change_set,
)
from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
from gtaf_factory.orchestrator.workflows.intervention import InterventionNotAllowedError

CHANGE_SET_OPTIONS = [
    Option("approve", "Approve", "run CI on this change set and continue"),
    Option("reject", "Reject", "send it back to the engineer with your comment"),
    Option("cancel", "Cancel workflow", "stop it for good"),
    Option("later", "Decide later", "back to the menu; resume it any time"),
]

_PAST = {
    ChangeSetDecision.APPROVE: "approved",
    ChangeSetDecision.REJECT: "rejected",
    ChangeSetDecision.CANCEL: "cancelled",
}

_KIND_LABELS = {
    "deleted_tests": "Deleted test files",
    "mass_deletion": "Many files deleted",
    "install_script": "Install scripts (run on every install, including CI)",
    "dependency": "Dependencies",
    "build_file": "Dependency and build files",
}


def render_change_set_card(pending: PendingChangeSet, glyphs) -> Panel:  # noqa: ANN001
    meta = Table.grid(padding=(0, 2))
    meta.add_column(style="muted", no_wrap=True)
    meta.add_column(overflow="fold")
    meta.add_row("Branch", pending.branch or "?")
    meta.add_row("Commit", (pending.commit_sha or "?")[:12])
    meta.add_row("Iteration", str(pending.iteration or "?"))
    parts: list = [
        Text(
            "The engineer's change was pushed to its own branch, but CI has not run on it yet. "
            "It touches things a person should see first.",
        ),
        Text(),
        meta,
    ]
    for kind, label in _KIND_LABELS.items():
        rows = [i for i in pending.items if i.get("kind") == kind]
        if rows:
            parts += [Text(), Text(label, style="warn")]
            parts += [Text(f"  {glyphs.dot} {r.get('path')}: {r.get('detail')}") for r in rows]
    return Panel(
        _group(parts),
        title=Text("Risky change set: your decision", style="brand"),
        title_align="left",
        border_style="warn",
    )


def _group(parts: list):  # noqa: ANN202
    from rich.console import Group

    return Group(*parts)


def change_set_gate(ctx: CliContext, workflow_id: uuid.UUID) -> GateOutcome:
    """Show the flagged change set and record the person's decision. Loops until one is made."""
    actor = ctx.actor.actor_id
    redraw = True
    while True:
        with ctx.session() as db:
            pending = pending_change_set(db, workflow_id)
        if pending is None:
            return GateOutcome.LATER
        if redraw:
            workflow_screen(ctx, workflow_id, WorkflowState.AWAITING_CHANGE_APPROVAL)
            ctx.console.print(render_change_set_card(pending, ctx.glyphs))
        redraw = True
        try:
            choice = ctx.prompter.select(
                "Your decision", CHANGE_SET_OPTIONS, default=len(CHANGE_SET_OPTIONS) - 1
            )
        except KeyboardInterrupt:
            return GateOutcome.LATER
        if choice.startswith("/"):
            run_command(ctx, choice)
            redraw = False
            continue
        if choice == "later":
            return GateOutcome.LATER
        comment: str | None = None
        try:
            if choice == "reject":
                comment = ctx.prompter.text(
                    "What should the engineer do instead? (required)", commands=False
                ).strip()
                if not comment:
                    ctx.console.print("A rejection needs a comment.", style="err", markup=False)
                    redraw = False
                    continue
            else:
                comment = ctx.prompter.text(
                    "Comment (optional, Enter to skip):", commands=False
                ).strip()
            if choice == "cancel" and not ctx.prompter.confirm(
                "Cancel this workflow? It cannot be resumed."
            ):
                continue
        except KeyboardInterrupt:
            continue
        decision = ChangeSetDecision(choice)
        try:
            with ctx.session() as db:
                ChangeSetService(db, policy=ctx.policy_factory()).decide(
                    workflow_id, decision=decision, decided_by=actor, comment=comment or None
                )
        except (InvalidWorkflowOperationError, InterventionNotAllowedError) as exc:
            ctx.console.print(str(exc), style="err", markup=False)
            redraw = False
            continue
        ctx.console.print(
            f"{ctx.glyphs.ok} Change set {_PAST[decision]} by {actor}.",
            style="ok" if decision is ChangeSetDecision.APPROVE else "warn",
            markup=False,
        )
        return {
            ChangeSetDecision.APPROVE: GateOutcome.APPROVED,
            ChangeSetDecision.REJECT: GateOutcome.REVISION_REQUESTED,
            ChangeSetDecision.CANCEL: GateOutcome.CANCELLED,
        }[decision]


__all__ = ["CHANGE_SET_OPTIONS", "change_set_gate", "render_change_set_card"]
