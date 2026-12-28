"""``factory demo ...``: the demo workflow's commands (development only).

factory demo init            run the whole workflow once; its outputs are saved as version 1
factory demo status          every agent's latest saved version and whether it is current
factory demo run design      run ONE agent on the saved outputs of the agents before it
factory demo show review     show a saved output (``show review 2`` for version 2)
factory demo versions pm     what changed between the saved versions
factory demo reset           forget the saved outputs (the database workflow is left alone)
"""

from __future__ import annotations

import logging
from typing import Any

import typer

from devtools.demo_workflow.render import (
    render_body,
    render_diff,
    render_header,
    render_status,
    render_versions,
)
from devtools.demo_workflow.runner import (
    DemoEnv,
    DemoError,
    capture_full_run,
    rerun,
    run_full,
    workflow_id_of,
)
from devtools.demo_workflow.statement import DEMO_STATEMENT, DEMO_TITLE
from devtools.demo_workflow.store import AGENTS, RERUNNABLE, DemoStore, DemoStoreError
from gtaf_factory.cli.settings import CliOptions

EXIT_OK, EXIT_ERROR, EXIT_USAGE = 0, 1, 2

demo_app = typer.Typer(
    help="DEVELOPMENT ONLY. A demo workflow whose agents can be re-run one at a time.",
    add_completion=False,
    no_args_is_help=True,
    context_settings={"help_option_names": ["-h", "--help"]},
)

ActorOption = typer.Option(None, "--actor", help="Who you are; recorded on every decision.")
PlainOption = typer.Option(False, "--plain", help="No colour, animation or symbols.")
DebugOption = typer.Option(False, "--debug", help="Show tracebacks and full error details.")
RepoOption = typer.Option(None, "--repo", help="The saved repository connection to work on.")
PushOption = typer.Option(
    False, "--allow-push", help="Allow the full run to push its branch and open a Draft MR."
)


def _options(
    actor: str | None, plain: bool, debug: bool, repo: str | None = None, push: bool = False
) -> CliOptions:
    return CliOptions(actor=actor, plain=plain, debug=debug, repo=repo, allow_push=push)


def _env(options: CliOptions, *, choose_repo: bool = False) -> DemoEnv:
    from gtaf_factory.cli.bootstrap import StartupError, build_context
    from gtaf_factory.cli.screens.repos import choose_target
    from gtaf_factory.orchestrator.repo_connections.service import RepoConnectionError

    if not options.debug:
        logging.disable(logging.CRITICAL)  # log lines would draw over the screen
    try:
        ctx = build_context(options)
    except StartupError as exc:
        raise DemoError(str(exc)) from exc
    if choose_repo:
        try:
            choose_target(ctx, options.repo)
        except RepoConnectionError as exc:
            raise DemoError(str(exc)) from exc
    return DemoEnv(ctx=ctx)


def _viewer(options: CliOptions) -> tuple[Any, Any]:
    """A console and glyphs for the commands that only read the saved outputs."""
    import sys

    from gtaf_factory.cli.context import console_encoding
    from gtaf_factory.cli.format import glyphs_for
    from gtaf_factory.cli.ui.theme import is_plain, make_console

    plain = is_plain(options.plain, sys.stdout)
    console = make_console(plain=plain, file=sys.stdout)
    return console, glyphs_for(console_encoding(console), plain=plain)


def _fail(exc: Exception, env: DemoEnv | None, options: CliOptions) -> int:
    if isinstance(exc, (DemoError, DemoStoreError)):
        typer.echo(f"factory demo: {exc}", err=True)
        return EXIT_USAGE
    if env is not None:
        from gtaf_factory.cli.driver import WorkflowDriver

        WorkflowDriver(env.ctx).report_error(exc)
    else:
        typer.echo(f"factory demo: {exc}", err=True)
    return EXIT_ERROR


# ----- init ---------------------------------------------------------------------------------------


@demo_app.command("init")
def init(
    statement: str = typer.Option(
        DEMO_STATEMENT, "--statement", help="The problem statement (default: the built-in one)."
    ),
    resume: bool = typer.Option(
        False, "--resume", help="Continue the existing demo workflow and save what is new."
    ),
    actor: str | None = ActorOption,
    plain: bool = PlainOption,
    debug: bool = DebugOption,
    repo: str | None = RepoOption,
    allow_push: bool = PushOption,
) -> None:
    """Run the whole workflow once through the real pipeline and save every agent's output (v1).

    You still make every human decision (the product gate, and the design gate if it is on);
    nothing is approved for you.
    """
    options = _options(actor, plain, debug, repo, allow_push)
    env: DemoEnv | None = None
    try:
        env = _env(options, choose_repo=not resume)
        result = run_full(env, statement=statement, title=DEMO_TITLE, resume=resume)
    except (KeyboardInterrupt, EOFError):
        if env is not None and env.store.exists():
            capture_full_run(env, workflow_id_of(env))
        typer.echo(
            "Stopped. What exists so far is saved; continue with `factory demo init --resume`."
        )
        raise typer.Exit(EXIT_OK) from None
    except Exception as exc:  # noqa: BLE001 - shown as a message, never a traceback
        raise typer.Exit(_fail(exc, env, options)) from None
    console = env.ctx.console
    console.print(f"Workflow ended at {result.state}.", markup=False)
    for version in result.saved:
        console.print(f"  saved {version.agent} v{version.version}", markup=False)
    if result.missing:
        console.print(
            f"  not produced yet: {', '.join(result.missing)}. Continue with "
            "`factory demo init --resume`.",
            style="warn",
            markup=False,
        )
    raise typer.Exit(EXIT_OK)


# ----- run ----------------------------------------------------------------------------------------


@demo_app.command("run")
def run(
    agent: str = typer.Argument(..., help=f"The agent to run alone: {', '.join(RERUNNABLE)}."),
    note: str = typer.Option("", "--note", "-m", help="What you changed (saved with the version)."),
    actor: str | None = ActorOption,
    plain: bool = PlainOption,
    debug: bool = DebugOption,
) -> None:
    """Run ONE agent on the saved outputs of the agents before it, show it, save it as a version.

    Nothing in the database changes, and the agents after it are not run.
    """
    options = _options(actor, plain, debug)
    env: DemoEnv | None = None
    try:
        env = _env(options)
        result = rerun(env, agent.lower(), note)
    except KeyboardInterrupt:
        typer.echo("Stopped. Nothing was saved.")
        raise typer.Exit(EXIT_OK) from None
    except Exception as exc:  # noqa: BLE001 - shown as a message, never a traceback
        raise typer.Exit(_fail(exc, env, options)) from None
    console, g = env.ctx.console, env.ctx.glyphs
    version = result.version
    if result.laid:
        console.print(
            f"Ran on: {', '.join(result.laid)} (saved, not yet in the database).",
            style="muted",
            markup=False,
        )
    console.print(render_header(version, env.store, g))
    console.print(render_body(version, env.store, g))
    console.print(render_diff(result.previous, version))
    console.print(f"{g.ok} Saved as {agent} v{version.version}.", style="ok", markup=False)
    raise typer.Exit(EXIT_OK)


# ----- reading ------------------------------------------------------------------------------------


@demo_app.command("status")
def status(plain: bool = PlainOption) -> None:
    """Every agent's latest saved version, what it was made from, and whether it is current."""
    options = _options(None, plain, False)
    console, g = _viewer(options)
    try:
        console.print(render_status(DemoStore(), g))
    except DemoStoreError as exc:
        typer.echo(f"factory demo: {exc}", err=True)
        raise typer.Exit(EXIT_USAGE) from None


@demo_app.command("show")
def show(
    agent: str = typer.Argument(..., help=f"One of {', '.join(AGENTS)}."),
    number: int | None = typer.Argument(None, help="The version (default: the latest)."),
    plain: bool = PlainOption,
) -> None:
    """Show a saved output in full."""
    console, g = _viewer(_options(None, plain, False))
    store = DemoStore()
    try:
        version = store.require_latest(agent) if number is None else store.get(agent, number)
        console.print(render_header(version, store, g))
        console.print(render_body(version, store, g))
    except DemoStoreError as exc:
        typer.echo(f"factory demo: {exc}", err=True)
        raise typer.Exit(EXIT_USAGE) from None


@demo_app.command("versions")
def versions(
    agent: str = typer.Argument(..., help=f"One of {', '.join(AGENTS)}."),
    plain: bool = PlainOption,
) -> None:
    """Every saved version of an agent, with what each was made from and what changed."""
    console, g = _viewer(_options(None, plain, False))
    store = DemoStore()
    try:
        store.manifest()
        console.print(render_versions(agent, store, g))
        saved = store.versions(agent)
        for previous, current in zip(saved, saved[1:], strict=False):
            console.print(render_diff(previous, current))
    except DemoStoreError as exc:
        typer.echo(f"factory demo: {exc}", err=True)
        raise typer.Exit(EXIT_USAGE) from None


# ----- reset --------------------------------------------------------------------------------------


@demo_app.command("reset")
def reset() -> None:
    """Forget the saved outputs so `factory demo init` can start over.

    The demo workflow in the database (and any branch it pushed) is not touched; the command
    prints how to delete the database rows.
    """
    store = DemoStore()
    workflow = None
    if store.exists():
        workflow = store.manifest().get("workflow_id")
    if not typer.confirm(f"Delete the saved demo outputs in {store.root}?"):
        raise typer.Exit(EXIT_OK)
    typer.echo("Deleted." if store.reset() else "There was nothing saved.")
    if workflow:
        typer.echo(
            "The workflow itself is still in the database. To remove it:\n"
            f"  python -m gtaf_factory.scripts.delete_workflows --id {str(workflow)[:8]} --delete"
        )
