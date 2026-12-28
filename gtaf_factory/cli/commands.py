"""Slash commands, available at every menu and input prompt (``/`` opens the command palette)."""

from __future__ import annotations

from collections.abc import Callable

from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.control import OpenWorkflow, QuitApp
from gtaf_factory.cli.queries import find_workflow

COMMANDS: list[tuple[str, str]] = [
    ("/new", "start a new workflow from a problem statement or @file"),
    ("/workflows", "workflows in progress"),
    ("/resume", "/resume <id>: continue a workflow"),
    ("/changes", "/changes <id>: the files the engineering agent changed"),
    ("/viewer", "/viewer [id]: open a workflow's changes in the browser, side by side"),
    ("/failure", "/failure <id>: why a workflow failed: expected, found, traceback, next steps"),
    ("/trace", "/trace <id>: the requirement-to-MR chain of a workflow"),
    ("/pipeline", "/pipeline [id]: check target GitLab CI pipeline for a workflow's branch"),
    ("/feedback", "/feedback [id]: record post-delivery review verdict and escaped defects"),
    (
        "/evaluate",
        "/evaluate [id]: view evaluation; /evaluate run <id> runs now; /evaluate jobs lists queue",
    ),
    ("/improve", "inspect queued self-improvement findings and propose a factory MR"),
    ("/audit", "/audit [30d|7d|24h]: measure quality metrics over recent workflows"),
    ("/repo", "/repo [name]: switch active repository or manage connections"),
    ("/copies", "the local copies of repositories and their saved versions"),
    ("/stacks", "the tech stacks the sandbox supports, and proposals to add more"),
    ("/toggles", "open feature toggles, session controls, models & keys"),
    ("/settings", "open feature toggles, session controls, models & keys"),
    ("/setup", "/setup [check]: run environment doctor (Docker, DB, proxies, sandbox images)"),
    ("/pc", "connect this PC's Docker to workflows on a shared server"),
    ("/clickup", "/clickup [check|sync]: check ClickUp setup or sync workflows"),
    ("/cost", "spend this month and all time, per agent and per model"),
    ("/status", "full status card: connections, models, target, spend, waiting"),
    ("/demo", "single-agent developer playground (development checkouts)"),
    ("/help", "list the commands and keyboard shortcuts"),
    ("/clear", "clear the screen"),
    ("/quit", "leave"),
]


def _help(ctx: CliContext, arg: str) -> None:
    ctx.console.print(
        Text(
            "Keys: ↑↓/jk move · 1-9 jump · Enter select · Esc/← back · Space toggle · "
            "r switch repo (Home) · c continue waiting (Home) · / command palette",
            style="muted",
        )
    )
    table = Table.grid(padding=(0, 2))
    table.add_column(style="accent", no_wrap=True)
    table.add_column()
    for name, description in COMMANDS:
        if name == "/settings":
            continue  # alias of /toggles
        table.add_row(name, description)
    ctx.console.print(table)


def _new(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.new_workflow import new_workflow

    workflow_id = new_workflow(ctx)
    if workflow_id is not None:
        raise OpenWorkflow(workflow_id)


def _status(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.status import show_status

    show_status(ctx)


def _cost(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.cost import show_cost

    show_cost(ctx)


def _workflows(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.workflows import show_workflows

    show_workflows(ctx)


def _copies(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.local_copies import show_copies

    show_copies(ctx)


def _viewer(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.viewer import open_workflow_viewer

    if arg:
        workflow_id = _resolve(ctx, arg, "/viewer [id]")
    else:
        workflow_id = ctx.current_workflow
        if workflow_id is None:
            ctx.console.print(
                "Usage: /viewer <id> (use /workflows to see ids)", style="warn", markup=False
            )
            return
    if workflow_id is not None:
        open_workflow_viewer(ctx, workflow_id)


def _resolve(ctx: CliContext, arg: str, usage: str):  # type: ignore[no-untyped-def]
    if not arg:
        ctx.console.print(f"Usage: {usage}", style="warn", markup=False)
        return None
    with ctx.session() as db:
        workflow = find_workflow(db, arg, ctx.repo_scope)
        if workflow is None:
            ctx.console.print(
                f"No single workflow matches {arg!r}. Use /workflows to see ids.",
                style="warn",
                markup=False,
            )
            return None
        return workflow.workflow_id


def _resume(ctx: CliContext, arg: str) -> None:
    workflow_id = _resolve(ctx, arg, "/resume <id>")
    if workflow_id is not None:
        raise OpenWorkflow(workflow_id)


def _trace(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.trace import show_trace

    workflow_id = _resolve(ctx, arg, "/trace <id>")
    if workflow_id is not None:
        show_trace(ctx, workflow_id)


def _changes(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.changes import show_changes

    workflow_id = _resolve(ctx, arg, "/changes <id>")
    if workflow_id is not None:
        show_changes(ctx, workflow_id)


def _stacks(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.stacks import show_stacks

    show_stacks(ctx)


def _failure(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.failure import show_failure

    workflow_id = _resolve(ctx, arg, "/failure <id>")
    if workflow_id is not None:
        show_failure(ctx, workflow_id)


def _pipeline(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.quality_hub import pipeline_screen

    target = _resolve(ctx, arg, "/pipeline <id>") if arg else ctx.current_workflow
    if target is None:
        ctx.console.print(
            "Usage: /pipeline <id> (use /workflows to see ids)", style="warn", markup=False
        )
        return
    pipeline_screen(ctx, target)


def _feedback(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.quality_hub import feedback_screen

    target = _resolve(ctx, arg, "/feedback [id]") if arg else None
    if arg and target is None:
        return
    feedback_screen(ctx, target)


def _audit(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.quality_hub import audit_screen

    audit_screen(ctx, initial_since=arg or None)


def _repo(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.repos import choose_target, quick_switch_repo
    from gtaf_factory.orchestrator.repo_connections.service import RepoConnectionError

    if arg:
        try:
            choose_target(ctx, arg)
        except RepoConnectionError as exc:
            ctx.console.print(str(exc), style="warn", markup=False)
        return
    quick_switch_repo(ctx)


def _toggles(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.info import settings_menu

    settings_menu(ctx)


def _setup(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.ops import setup_screen

    check_only = arg.strip().lower() == "check"
    setup_screen(ctx, check_only=check_only)


def _pc(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.ops import pc_screen

    pc_screen(ctx, initial_server=arg or None)


def _clickup(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.ops import clickup_screen

    clickup_screen(ctx, initial_action=arg or None)


def _demo(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.screens.ops import demo_screen

    demo_screen(ctx)


def _evaluate(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.self_improve_ui import (
        run_evaluation_now,
        show_evaluation_for_workflow,
        show_evaluation_jobs,
    )

    words = arg.split()
    if words and words[0] == "jobs":
        show_evaluation_jobs(ctx)
        return
    if words and words[0] == "run":
        rest = " ".join(words[1:])
        target = _resolve(ctx, rest, "/evaluate run <id>") if rest else ctx.current_workflow
        if target is None:
            ctx.console.print("Usage: /evaluate run <id> (use /workflows to see ids)", style="warn")
            return
        run_evaluation_now(ctx, target)
        return
    workflow_id = _resolve(ctx, arg, "/evaluate [id]") if arg else ctx.current_workflow
    if workflow_id is None:
        ctx.console.print("Usage: /evaluate <id> (use /workflows to see ids)", style="warn")
        return
    show_evaluation_for_workflow(ctx, workflow_id)


def _improve(ctx: CliContext, arg: str) -> None:
    from gtaf_factory.cli.self_improve_ui import show_improve_queue

    show_improve_queue(ctx)


def _clear(ctx: CliContext, arg: str) -> None:
    ctx.clear_screen()


def _quit(ctx: CliContext, arg: str) -> None:
    raise QuitApp


#: Commands that open a screen of their own (they clear the terminal), so the menu they were
#: typed at redraws its home screen when they return. The others only print.
SCREEN_COMMANDS = frozenset(
    {
        "/changes",
        "/failure",
        "/clear",
        "/new",
        "/repo",
        "/toggles",
        "/settings",
        "/setup",
        "/pc",
        "/clickup",
        "/pipeline",
        "/feedback",
        "/audit",
        "/demo",
    }
)


HANDLERS: dict[str, Callable[[CliContext, str], None]] = {
    "/new": _new,
    "/help": _help,
    "/status": _status,
    "/cost": _cost,
    "/workflows": _workflows,
    "/copies": _copies,
    "/viewer": _viewer,
    "/resume": _resume,
    "/trace": _trace,
    "/changes": _changes,
    "/stacks": _stacks,
    "/failure": _failure,
    "/pipeline": _pipeline,
    "/feedback": _feedback,
    "/audit": _audit,
    "/repo": _repo,
    "/toggles": _toggles,
    "/settings": _toggles,
    "/setup": _setup,
    "/pc": _pc,
    "/clickup": _clickup,
    "/demo": _demo,
    "/evaluate": _evaluate,
    "/improve": _improve,
    "/clear": _clear,
    "/quit": _quit,
}


def run_command(ctx: CliContext, line: str) -> None:
    """Run one ``/command arg`` line. Unknown commands say so; ``/quit``, ``/resume`` and ``/new``
    raise the control exceptions the main loop handles."""
    name, _, arg = line.strip().partition(" ")
    handler = HANDLERS.get(name.lower())
    if handler is None:
        ctx.console.print(f"Unknown command {name}. Type /help.", style="warn", markup=False)
        return
    handler(ctx, arg.strip())
