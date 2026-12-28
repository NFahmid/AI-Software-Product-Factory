"""The ``factory`` command: the entry point of the interactive CLI."""

from __future__ import annotations

import logging
from collections.abc import Sequence

import typer

from gtaf_factory.cli import __version__
from gtaf_factory.cli.settings import CliOptions

HELP = (
    "Interactive terminal for the AI Software Factory.\n\n"
    "Run `factory` for the menu: start a workflow, decide at the product gate, watch each stage "
    "and see what it costs. Human decisions are always an explicit choice at a prompt; the CLI "
    "has no auto-approve and never merges anything."
)

app = typer.Typer(
    help=HELP,
    add_completion=False,
    no_args_is_help=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_WAITING = 0, 1, 2, 3


def _version(value: bool) -> None:
    if value:
        typer.echo(f"factory {__version__}")
        raise typer.Exit()


ActorOption = typer.Option(None, "--actor", help="Who you are; recorded on every decision.")
PlainOption = typer.Option(False, "--plain", help="No colour, animation or symbols.")
DebugOption = typer.Option(False, "--debug", help="Show tracebacks and full error details.")
PushOption = typer.Option(
    False,
    "--allow-push",
    help="Allow pushing branches and opening Draft MRs on the real GitLab remote. "
    "Without it, a run is a dry run (everything except the push).",
)
LocalOption = typer.Option(
    False, "--local-fixture", help="Work on a local bare repository instead of GitLab."
)
RepoOption = typer.Option(
    None,
    "--repo",
    help="Work on a saved repository connection (its name or group/project), or 'default' for "
    "the .env repository. Without it you are asked at start-up.",
)
DiscardVersionOption = typer.Option(
    False,
    "--discard-version",
    help="When the workflow ends, discard its local version instead of saving it. Only local "
    "files change; the branch and Draft MR on GitLab are not affected.",
)
DeleteCopyOption = typer.Option(
    False,
    "--delete-local-copy",
    help="When the workflow ends, delete its local copy of the repository instead of keeping it.",
)


AttachOption: list[str] | None = typer.Option(
    None,
    "--attach",
    help="A file to go with the request: a path, or mockup:path, bug:path, reference:path. "
    "Repeatable.",
)
RunAppOption = typer.Option(
    False,
    "--run-app",
    help="Run the project's app in the sandbox while the agents work (needs "
    "LOCAL_PREVIEW_APP_ENABLED=true). Interactive sessions do this without the flag.",
)


def _options(
    actor: str | None,
    plain: bool,
    debug: bool,
    allow_push: bool,
    local_fixture: bool,
    repo: str | None = None,
    discard_version: bool = False,
    delete_local_copy: bool = False,
    run_app: bool = False,
) -> CliOptions:
    return CliOptions(
        actor=actor,
        plain=plain,
        debug=debug,
        allow_push=allow_push,
        local_fixture=local_fixture,
        repo=repo,
        discard_version=discard_version,
        delete_local_copy=delete_local_copy,
        run_app=run_app,
    )


def _database_unreachable() -> str:
    """What to say when the database does not answer: where it looked and how to start it."""
    from sqlalchemy.engine import make_url

    from gtaf_factory.database.config import settings

    url = make_url(settings.database_url)
    where = f"{url.host or 'localhost'}:{url.port or 5432}"
    lines = [
        f"factory: cannot reach the database at {where} (database {url.database}).",
        "  The database runs in Docker. Start Docker Desktop, then run:",
        "      docker compose up -d postgres",
        "  (or `docker start gtaf-postgres` if the container exists), then run factory again.",
        "  If the container is up, check DATABASE_URL in .env.",
    ]
    return "\n".join(lines)


def _start(options: CliOptions, problem: str | None, attach: Sequence[str] = ()) -> int:
    from gtaf_factory.cli.bootstrap import StartupError, build_context
    from gtaf_factory.cli.control import QuitApp
    from gtaf_factory.cli.driver import WorkflowDriver
    from gtaf_factory.cli.screens.main_menu import run_main_menu
    from gtaf_factory.cli.screens.new_workflow import quick_workflow
    from gtaf_factory.cli.screens.repos import choose_target
    from gtaf_factory.orchestrator.repo_connections.service import RepoConnectionError

    if options.local_fixture and options.allow_push:
        typer.echo("factory: --local-fixture and --allow-push exclude each other.", err=True)
        return EXIT_USAGE
    if not options.debug:
        logging.disable(logging.CRITICAL)  # log lines would draw over the screen; errors are shown
    try:
        ctx = build_context(options)
    except StartupError as exc:
        typer.echo(f"factory: {exc}", err=True)
        return EXIT_USAGE

    if not ctx.db_check():
        typer.echo(_database_unreachable(), err=True)
        return EXIT_ERROR

    from gtaf_factory.cli.self_improve_ui import start_evaluation_worker

    start_evaluation_worker(ctx)  # off unless enabled; works queued evaluations in the background

    try:
        choose_target(ctx, options.repo)
    except RepoConnectionError as exc:
        typer.echo(f"factory: {exc}", err=True)
        return EXIT_USAGE
    except (KeyboardInterrupt, EOFError):
        return EXIT_OK

    from gtaf_factory.cli.app_sessions import stop_all_apps
    from gtaf_factory.cli.shots import stop_shot_worker
    from gtaf_factory.cli.viewer import stop_viewer

    try:
        if problem is None:
            run_main_menu(ctx)
            return EXIT_OK
        workflow_id = quick_workflow(ctx, problem, attach)
        if workflow_id is None:
            return EXIT_USAGE
        WorkflowDriver(ctx).drive(workflow_id)
        return EXIT_OK
    except EOFError:
        ctx.console.print(
            "No input is available for the next decision; the workflow waits for you "
            "(run `factory` and resume it).",
            style="warn",
            markup=False,
        )
        return EXIT_WAITING
    except QuitApp:
        return EXIT_OK
    except KeyboardInterrupt:
        ctx.console.print("Interrupted.", style="muted")
        return 130
    finally:
        stop_all_apps(ctx)  # a running app's containers never outlive the CLI
        stop_shot_worker(ctx)  # a running capture gets a short grace period
        stop_viewer(ctx)  # the viewer lives as long as this process


@app.callback(invoke_without_command=True)
def root(
    ctx: typer.Context,
    actor: str | None = ActorOption,
    plain: bool = PlainOption,
    debug: bool = DebugOption,
    allow_push: bool = PushOption,
    local_fixture: bool = LocalOption,
    repo: str | None = RepoOption,
    run_app: bool = RunAppOption,
    version: bool = typer.Option(
        False, "--version", callback=_version, is_eager=True, help="Show the version and exit."
    ),
) -> None:
    ctx.obj = _options(actor, plain, debug, allow_push, local_fixture, repo, run_app=run_app)
    if ctx.invoked_subcommand is None:
        raise typer.Exit(_start(ctx.obj, None))


@app.command("run")
def run(
    ctx: typer.Context,
    problem: str = typer.Argument(..., help="The problem statement, or @path/to/file.md."),
    attach: list[str] | None = AttachOption,
    actor: str | None = ActorOption,
    plain: bool = PlainOption,
    debug: bool = DebugOption,
    allow_push: bool = PushOption,
    local_fixture: bool = LocalOption,
    repo: str | None = RepoOption,
    discard_version: bool = DiscardVersionOption,
    delete_local_copy: bool = DeleteCopyOption,
    run_app: bool = RunAppOption,
) -> None:
    """Quick start: create a workflow from PROBLEM and run it up to the product decision."""
    base: CliOptions = ctx.obj
    options = _options(
        actor or base.actor,
        plain or base.plain,
        debug or base.debug,
        allow_push or base.allow_push,
        local_fixture or base.local_fixture,
        repo or base.repo,
        discard_version,
        delete_local_copy,
        run_app or base.run_app,
    )
    raise typer.Exit(_start(options, problem, attach or []))


pc_app = typer.Typer(
    help="Run the heavy steps on your own PC while the workflows stay on the shared server.",
    no_args_is_help=True,
)
app.add_typer(pc_app, name="pc")


def _pc_context(server: str, server_env: str, remote_port: int, local_port: int):
    from gtaf_factory.cli import pc as pc_cli
    from gtaf_factory.factory_common.home import ensure_home

    return pc_cli.PcContext(
        server=server,
        root=ensure_home(),
        say=typer.echo,
        server_env=server_env,
        remote_db_port=remote_port,
        local_db_port=local_port,
    )


@pc_app.command("check")
def pc_check(
    server: str = typer.Argument(
        ..., help="The server you log in to, e.g. ubuntu@server.example.com."
    ),
) -> None:
    """Report whether this PC can run the heavy steps: Docker, memory, disk, SSH to the server."""
    from gtaf_factory.cli import pc as pc_cli
    from gtaf_factory.cli import setup as setup_cli

    ctx = _pc_context(
        server,
        pc_cli.DEFAULT_SERVER_ENV,
        pc_cli.DEFAULT_REMOTE_DB_PORT,
        pc_cli.DEFAULT_LOCAL_DB_PORT,
    )
    results = pc_cli.check_pc(ctx)
    for line in setup_cli.render(results):
        typer.echo(line)
    raise typer.Exit(setup_cli.exit_code(results))


@pc_app.command("connect")
def pc_connect(
    server: str = typer.Argument(
        ..., help="The server you log in to, e.g. ubuntu@server.example.com."
    ),
    actor: str = typer.Option("", "--actor", help="Who you are; recorded on every decision."),
    repo: str = typer.Option("", "--repo", help="A saved repository connection, or 'default'."),
    allow_push: bool = typer.Option(
        False, "--allow-push", help="Allow pushing branches and opening Draft MRs."
    ),
    server_env: str = typer.Option("/etc/gtaf-factory/env", help="The server's settings file."),
    database_url: str = typer.Option(
        "", "--database-url", help="The server database's address, when it cannot be read over SSH."
    ),
    remote_port: int = typer.Option(15432, help="The database's port on the server."),
    local_port: int = typer.Option(25432, "--local-port", help="The tunnel's port on this PC."),
    accept_pc_checks: bool = typer.Option(
        False, "--accept-pc-checks", help="Skip the confirmation that this PC may run the sandbox."
    ),
) -> None:
    """Run the factory on THIS PC (its Docker) against the server's workflows.

    Checks the PC, asks you to confirm, opens an SSH tunnel to the server's database and starts the
    normal menu. Resume the workflow that ran out of memory from there. The tunnel closes when the
    menu closes."""
    import os
    import subprocess

    from gtaf_factory.cli import pc as pc_cli
    from gtaf_factory.cli import setup as setup_cli

    ctx = _pc_context(server, server_env, remote_port, local_port)
    results = pc_cli.check_pc(ctx)
    for line in setup_cli.render(results):
        typer.echo(line)
    if setup_cli.exit_code(results) != 0:
        typer.echo("This PC is not ready: fix the lines marked FAIL, then run this again.")
        raise typer.Exit(1)
    if not accept_pc_checks and not typer.confirm(pc_cli.confirmation_text(ctx), default=False):
        typer.echo("Nothing was changed; the run stays on the server.")
        raise typer.Exit(1)
    tunnel = None
    try:
        remote_url = database_url or pc_cli.fetch_database_url(ctx)
        tunnel = pc_cli.open_tunnel(ctx)
        url = pc_cli.tunnel_url(remote_url, local_port)
        problem = pc_cli.schema_problem(url)
        if problem:
            raise pc_cli.PcError(problem)
        typer.echo(
            f"Connected to the workflows on {server}. The sandbox will use this PC's Docker."
        )
        extra: list[str] = []
        if actor:
            extra += ["--actor", actor]
        if repo:
            extra += ["--repo", repo]
        if allow_push:
            extra.append("--allow-push")
        code = subprocess.call(  # noqa: S603 - fixed argv, no shell
            pc_cli.child_command(extra), env=pc_cli.child_environment(url, dict(os.environ))
        )
    except pc_cli.PcError as exc:
        typer.echo(f"factory: {exc}")
        raise typer.Exit(1) from exc
    finally:
        if tunnel is not None:
            pc_cli.close_tunnel(tunnel)
    raise typer.Exit(code)


@app.command("setup")
def setup(
    check: bool = typer.Option(
        False, "--check", help="Only report what is missing; change nothing."
    ),
) -> None:
    """Get this PC ready: Docker, .env, database, proxies and the default sandbox image.

    Only what is wrong is fixed, so running it again changes nothing. The images for a
    repository's own stacks (Node, Python, Flutter, Android) are built when you connect it."""
    from gtaf_factory.cli import setup as setup_cli
    from gtaf_factory.factory_common.home import ensure_home

    ctx = setup_cli.SetupContext(
        root=ensure_home(), host=setup_cli.Host(), fix=not check, say=typer.echo
    )
    results = setup_cli.run_setup(ctx)
    for line in setup_cli.render(results):
        typer.echo(line)
    code = setup_cli.exit_code(results)
    typer.echo(
        "Ready. Run `factory` to connect a repository."
        if code == 0
        else "Not ready: fix the lines marked FAIL, then run `factory setup` again."
    )
    raise typer.Exit(code)


# The learning loop (WS7): factory feedback / audit / pipeline.
from gtaf_factory.cli import quality as _quality  # noqa: E402

_quality.register(app)

# The Draft MR after it is opened (``factory mr sync`` / ``show`` / ``address``).
from gtaf_factory.cli import mr_cmd as _mr_cmd  # noqa: E402

_mr_cmd.register(app)

# ClickUp (``factory clickup check`` / ``sync``): the integration itself is switched on by settings.
from gtaf_factory.cli import clickup_cmd as _clickup_cmd  # noqa: E402

_clickup_cmd.register(app)

# Full automation (``factory automation status|on|off|log|tasks|limits|serve ...``).
from gtaf_factory.cli import automation_cmd as _automation_cmd  # noqa: E402

_automation_cmd.register(app)

# DEVELOPMENT ONLY: the demo workflow (``factory demo ...``). Delete this block together with the
# ``devtools/`` package before production; nothing else refers to it.
try:
    from devtools.demo_workflow.commands import demo_app

    app.add_typer(demo_app, name="demo")
except ImportError:  # pragma: no cover - the package is absent in production
    pass


def main() -> None:
    from gtaf_factory.factory_common.home import load_environment

    load_environment()
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
