"""System & Integrations Hub: Environment Doctor, Remote PC Bridge, ClickUp, Spend & Playground."""

from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Sequence

from rich.table import Table
from rich.text import Text
from sqlalchemy import select

from gtaf_factory.cli import pc as pc_cli
from gtaf_factory.cli import setup as setup_cli
from gtaf_factory.cli.clickup_cmd import RECOMMENDED
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.screens.cost import cost_screen
from gtaf_factory.cli.screens.info import category_settings_screen
from gtaf_factory.cli.screens.status import show_status
from gtaf_factory.cli.screens.workflows import pick_workflow
from gtaf_factory.cli.settings import read_config, write_config
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.theme import minimal_table
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.home import ensure_home
from gtaf_factory.integrations.clickup.client import ClickUpClient, ClickUpError
from gtaf_factory.integrations.clickup.config import load_settings as load_clickup_settings
from gtaf_factory.integrations.clickup.hooks import sync_workflow_now
from gtaf_factory.integrations.clickup.render import STATUS_CHOICES

CONFIG_PC_SERVER = "pc_server"

_STATUS_STYLE = {
    "ok": ("ok", "✓ ok"),
    "fixed": ("ok", "✓ fixed"),
    "warn": ("warn", "! warn"),
    "fail": ("err", "✗ FAIL"),
}


def _demo_available() -> bool:
    try:
        import devtools.demo_workflow.runner  # noqa: F401

        return True
    except ImportError:
        return False


def _render_setup_results(ctx: CliContext, results: Sequence[setup_cli.Result], title: str) -> None:
    table = minimal_table(title=title, expand=False)
    table.add_column("Step", no_wrap=True, style="key")
    table.add_column("Status", no_wrap=True)
    table.add_column("Detail & guidance", overflow="fold")
    for r in results:
        style, label = _STATUS_STYLE.get(r.status, ("muted", r.status))
        detail = r.detail
        if r.hint and r.status in {"warn", "fail", "fixed"}:
            detail = f"{detail}\n→ {r.hint}" if detail else f"→ {r.hint}"
        table.add_row(r.name, Text(label, style=style), detail)
    ctx.console.print(table)


# ----- Environment Doctor (factory setup) ----------------------------------------------------


def setup_screen(ctx: CliContext, *, check_only: bool = True) -> None:
    """Interactive Environment Doctor: inspect readiness and optionally fix/build missing items."""
    fix_now = not check_only
    while True:
        begin_screen(ctx, "System & integrations", "Environment doctor")
        mode_desc = (
            "Repairing & building missing components..."
            if fix_now
            else "Checking host readiness..."
        )
        setup_ctx = setup_cli.SetupContext(
            root=ensure_home(),
            host=setup_cli.Host(),
            fix=fix_now,
            say=lambda line: ctx.console.print(f"  {line}", style="muted", markup=False),
        )
        if ctx.plain or fix_now:
            ctx.console.print(mode_desc, style="muted")
            results = setup_cli.run_setup(setup_ctx)
        else:
            with ctx.console.status(mode_desc, spinner="dots"):
                results = setup_cli.run_setup(setup_ctx)

        _render_setup_results(ctx, results, "Environment readiness")
        has_issues = any(r.status in {"fail", "warn"} for r in results)
        if not has_issues:
            ctx.console.print(f"{ctx.glyphs.ok} Everything is ready.", style="ok")
        if not ctx.prompter.interactive:
            return

        fix_now = False
        options = [
            Option(
                "fix",
                "Fix & build missing components",
                "create .env if absent, migrate DB, start proxies & build default sandbox image",
            ),
            Option("recheck", "Re-run read-only check", "inspect without changing anything"),
            Option("back", "Back"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=0 if has_issues else 2)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice == "fix":
            fix_now = True


# ----- Remote Server -> Local PC Bridge (factory pc) -----------------------------------------


def pc_screen(ctx: CliContext, *, initial_server: str | None = None) -> None:
    """Interactive Remote Server Bridge (``factory pc check`` / ``factory pc connect``)."""
    remembered = initial_server or read_config(ctx.config_dir).get(CONFIG_PC_SERVER, "")
    server = remembered
    while True:
        begin_screen(ctx, "System & integrations", "Remote server bridge")
        ctx.console.print(
            Text(
                "Run heavy Docker builds/tests on THIS PC while workflows stay in the shared "
                "server's database over an outbound SSH tunnel.",
                style="muted",
            )
        )
        if not ctx.prompter.interactive:
            wait_back(ctx)
            return

        if not server:
            try:
                server = ctx.prompter.text(
                    "Shared server SSH login (e.g. ubuntu@server.example.com; empty cancels)",
                    default=remembered,
                    commands=False,
                ).strip()
            except KeyboardInterrupt:
                return
            if not server:
                return
            write_config(ctx.config_dir, {CONFIG_PC_SERVER: server})

        ctx.console.print(Text(f"Server: {server}", style="key"))
        options = [
            Option(
                "check",
                "Check PC & SSH readiness",
                "verify local Docker memory, free disk and passwordless SSH key login",
            ),
            Option(
                "connect",
                "Open SSH tunnel & connect session",
                "forward server PostgreSQL and open a connected Factory session on this PC",
            ),
            Option("change", "Change server address", f"currently {server}"),
            Option("back", "Back"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=0)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice == "change":
            server = ""
            continue

        pc_ctx = pc_cli.PcContext(
            server=server,
            root=ensure_home(),
            say=lambda line: ctx.console.print(line, style="muted", markup=False),
        )
        with ctx.console.status(
            f"Checking local Docker, disk and SSH to {server}...", spinner="dots"
        ):
            results = pc_cli.check_pc(pc_ctx)
        _render_setup_results(ctx, results, f"PC & SSH check ({server})")

        if choice == "check":
            wait_back(ctx, "Continue")
            continue

        if setup_cli.exit_code(results) != 0:
            ctx.console.print(
                "Fix the FAIL items above before opening a tunnel.", style="err", markup=False
            )
            wait_back(ctx, "Continue")
            continue

        if not ctx.prompter.confirm(pc_cli.confirmation_text(pc_ctx), default=False):
            ctx.console.print("Cancelled; nothing was changed.", style="muted")
            continue

        tunnel = None
        try:
            remote_url = pc_cli.fetch_database_url(pc_ctx)
            tunnel = pc_cli.open_tunnel(pc_ctx)
            url = pc_cli.tunnel_url(remote_url, pc_ctx.local_db_port)
            problem = pc_cli.schema_problem(url)
            if problem:
                raise pc_cli.PcError(problem)
            ctx.console.print(
                f"{ctx.glyphs.ok} Tunnel open to {server}. Launching connected session...",
                style="ok",
                markup=False,
            )
            extra = ["--actor", ctx.actor.actor_id]
            if ctx.options.allow_push:
                extra.append("--allow-push")
            subprocess.call(  # noqa: S603 - fixed argv, no shell
                pc_cli.child_command(extra),
                env=pc_cli.child_environment(url, dict(os.environ)),
            )
        except pc_cli.PcError as exc:
            ctx.console.print(f"{ctx.glyphs.failed} {exc}", style="err", markup=False)
            wait_back(ctx, "Continue")
        finally:
            if tunnel is not None:
                pc_cli.close_tunnel(tunnel)


# ----- ClickUp Integration (factory clickup) -------------------------------------------------


def sync_single_clickup(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """Sync one workflow to ClickUp interactively."""
    settings = load_clickup_settings()
    if not settings.enabled:
        ctx.console.print(
            "ClickUp is not configured yet (set CLICKUP_API_TOKEN and CLICKUP_ROOT_FOLDER_ID in "
            "Toggles & settings → ClickUp & Factory repo settings).",
            style="warn",
            markup=False,
        )
        wait_back(ctx, "Back")
        return
    try:
        with ctx.console.status("Syncing workflow to ClickUp...", spinner="dots"):
            result = sync_workflow_now(workflow_id, settings)
    except ClickUpError as exc:
        ctx.console.print(f"ClickUp sync failed: {exc}", style="err", markup=False)
        wait_back(ctx, "Back")
        return
    link = f" ({result.task_url})" if result.task_url else ""
    ctx.console.print(f"{ctx.glyphs.ok} ClickUp: {result.outcome}{link}", style="ok", markup=False)
    wait_back(ctx, "Back")


def _check_clickup(ctx: CliContext) -> None:
    settings = load_clickup_settings()
    if not settings.token:
        ctx.console.print("CLICKUP_API_TOKEN is not set.", style="warn")
        return
    if not settings.clickup_root_folder_id:
        ctx.console.print("CLICKUP_ROOT_FOLDER_ID is not set.", style="warn")
        return
    client = ClickUpClient(settings)
    try:
        with ctx.console.status("Reading ClickUp folder & statuses...", spinner="dots"):
            folder = client.get_root()
    except ClickUpError as exc:
        ctx.console.print(f"ClickUp rejected the check: {exc}", style="err", markup=False)
        return
    finally:
        client.close()

    lists = [str(x.get("name")) for x in folder.get("lists") or [] if isinstance(x, dict)]
    available = [
        str(s.get("status")).lower() for s in folder.get("statuses") or [] if isinstance(s, dict)
    ]
    ctx.console.print(
        f"{ctx.glyphs.ok} Folder {folder.get('name')!r} (id {settings.clickup_root_folder_id}) · "
        f"Lists: {', '.join(lists) if lists else 'none yet'}",
        style="ok",
        markup=False,
    )
    table = minimal_table(title="Stage → ClickUp status mapping", expand=False)
    table.add_column("Stage group", style="key")
    table.add_column("Matched ClickUp status")
    table.add_column("Recommendation", style="muted")
    for group, choices in STATUS_CHOICES.items():
        used = next((c for c in choices if c in available), None)
        table.add_row(
            group,
            Text(f"'{used}'", style="ok") if used else Text("none (left unchanged)", style="warn"),
            "" if used == choices[0] else f"add status '{RECOMMENDED[group]}'",
        )
    ctx.console.print(table)


def clickup_screen(ctx: CliContext, *, initial_action: str | None = None) -> None:
    """Interactive ClickUp integration hub."""
    run_check_first = (initial_action or "").strip().lower() == "check"
    while True:
        begin_screen(ctx, "System & integrations", "ClickUp integration")
        settings = load_clickup_settings()
        status_txt = (
            Text(f"● Enabled (folder {settings.clickup_root_folder_id})", style="ok")
            if settings.enabled
            else Text("◌ Disabled (token or folder ID missing)", style="muted")
        )
        ctx.console.print(Text.assemble(("Status: ", "muted"), status_txt))
        if run_check_first:
            _check_clickup(ctx)
            run_check_first = False
        if not ctx.prompter.interactive:
            return

        options = [
            Option("check", "Verify ClickUp token, folder & statuses", "read-only connection test"),
            Option("sync_one", "Sync a single workflow to ClickUp", "create or update its task"),
            Option("sync_all", "Sync all workflows to ClickUp", "asks confirmation first"),
            Option("configure", "Configure ClickUp token & folder ID", "open .env settings"),
            Option("back", "Back"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=4)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice == "check":
            run_check_first = True
        elif choice == "sync_one":
            wf_id = pick_workflow(ctx, "Sync workflow to ClickUp", include_terminal=True)
            if wf_id is not None:
                sync_single_clickup(ctx, wf_id)
        elif choice == "sync_all":
            if not settings.enabled:
                ctx.console.print("Configure ClickUp token and folder ID first.", style="warn")
                wait_back(ctx, "Continue")
                continue
            with ctx.session() as db:
                ids = list(db.scalars(select(Workflow.workflow_id).order_by(Workflow.created_at)))
            if not ids:
                ctx.console.print("No workflows in database.", style="muted")
                wait_back(ctx, "Continue")
                continue
            if ctx.prompter.confirm(
                f"Create or update ClickUp tasks for all {len(ids)} workflows?"
            ):
                failures = 0
                for wid in ids:
                    try:
                        res = sync_workflow_now(wid, settings)
                        ctx.console.print(
                            f"  {str(wid)[:8]}: {res.outcome}", style="ok", markup=False
                        )
                    except ClickUpError as exc:
                        failures += 1
                        ctx.console.print(f"  {str(wid)[:8]}: {exc}", style="err", markup=False)
                ctx.console.print(
                    f"Done ({len(ids) - failures} ok, {failures} failed).",
                    style="warn" if failures else "ok",
                )
                wait_back(ctx, "Continue")
        elif choice == "configure":
            category_settings_screen(ctx, "integrations", "ClickUp & Factory repo settings")


# ----- Developer Playground (factory demo, dev-only) -----------------------------------------


def demo_screen(ctx: CliContext) -> None:
    """Interactive UI wrapper around ``devtools.demo_workflow`` when present."""
    begin_screen(ctx, "System & integrations", "Developer agent playground")
    if not _demo_available():
        ctx.console.print(
            "The developer playground (`devtools/demo_workflow`) is only present in source "
            "checkouts, not packaged builds.",
            style="muted",
        )
        wait_back(ctx, "Back")
        return

    from devtools.demo_workflow.render import (
        render_body,
        render_diff,
    )
    from devtools.demo_workflow.render import (
        render_header as render_demo_header,
    )
    from devtools.demo_workflow.render import (
        render_status as render_demo_status,
    )
    from devtools.demo_workflow.render import (
        render_versions as render_demo_versions,
    )
    from devtools.demo_workflow.runner import DemoEnv, rerun, run_full
    from devtools.demo_workflow.statement import DEMO_STATEMENT, DEMO_TITLE
    from devtools.demo_workflow.store import AGENTS, RERUNNABLE, DemoStore, DemoStoreError

    while True:
        begin_screen(ctx, "System & integrations", "Developer agent playground")
        store = DemoStore()
        if store.exists():
            try:
                ctx.console.print(render_demo_status(store, ctx.glyphs))
            except DemoStoreError as exc:
                ctx.console.print(str(exc), style="warn", markup=False)
        else:
            ctx.console.print(
                "No saved demo run yet. Choose 'Initialize full demo workflow' to capture v1.",
                style="muted",
            )
        if not ctx.prompter.interactive:
            return

        options = [
            Option("init", "Initialize / resume full demo workflow", "run pipeline and capture v1"),
            Option("rerun", "Re-run a single agent", f"one of {', '.join(RERUNNABLE)}"),
            Option("show", "Show a saved agent output", f"one of {', '.join(AGENTS)}"),
            Option("versions", "Compare saved versions of an agent", "diff between v1, v2..."),
            Option("reset", "Reset saved demo outputs", "clears local demo store"),
            Option("back", "Back"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=5)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        env = DemoEnv(ctx=ctx)
        try:
            if choice == "init":
                res = run_full(
                    env, statement=DEMO_STATEMENT, title=DEMO_TITLE, resume=store.exists()
                )
                ctx.console.print(f"Demo workflow ended at {res.state}.", style="ok", markup=False)
                wait_back(ctx, "Continue")
            elif choice == "rerun":
                ag_opts = [Option(a, a) for a in RERUNNABLE] + [Option("back", "Cancel")]
                agent = ctx.prompter.select("Re-run which agent?", ag_opts)
                if agent in RERUNNABLE:
                    note = ctx.prompter.text("Version note (optional)", commands=False).strip()
                    out = rerun(env, agent, note)
                    ctx.console.print(render_demo_header(out.version, store, ctx.glyphs))
                    ctx.console.print(render_body(out.version, store, ctx.glyphs))
                    ctx.console.print(render_diff(out.previous, out.version))
                    wait_back(ctx, "Continue")
            elif choice == "show":
                ag_opts = [Option(a, a) for a in AGENTS] + [Option("back", "Cancel")]
                agent = ctx.prompter.select("Show output of which agent?", ag_opts)
                if agent in AGENTS:
                    ver = store.require_latest(agent)
                    ctx.console.print(render_demo_header(ver, store, ctx.glyphs))
                    ctx.console.print(render_body(ver, store, ctx.glyphs))
                    wait_back(ctx, "Continue")
            elif choice == "versions":
                ag_opts = [Option(a, a) for a in AGENTS] + [Option("back", "Cancel")]
                agent = ctx.prompter.select("Compare versions of which agent?", ag_opts)
                if agent in AGENTS:
                    ctx.console.print(render_demo_versions(agent, store, ctx.glyphs))
                    saved = store.versions(agent)
                    for prev, curr in zip(saved, saved[1:], strict=False):
                        ctx.console.print(render_diff(prev, curr))
                    wait_back(ctx, "Continue")
            elif choice == "reset":
                if ctx.prompter.confirm(f"Delete saved demo outputs in {store.root}?"):
                    store.reset()
                    ctx.console.print("Demo outputs cleared.", style="ok")
                    wait_back(ctx, "Continue")
        except Exception as exc:  # noqa: BLE001
            ctx.console.print(f"Playground error: {exc}", style="err", markup=False)
            wait_back(ctx, "Continue")


# ----- System & Integrations Hub -------------------------------------------------------------


def status_screen(ctx: CliContext) -> None:
    begin_screen(ctx, "System & integrations", "System status")
    show_status(ctx)
    wait_back(ctx, "Back")


def system_hub_screen(ctx: CliContext) -> None:
    """Unified System, Setup & Integrations Hub."""
    while True:
        begin_screen(ctx, "System & integrations")
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="muted", no_wrap=True)
        grid.add_column()
        cu = load_clickup_settings()
        grid.add_row(
            "ClickUp sync",
            Text("enabled", style="ok") if cu.enabled else Text("not configured", style="muted"),
        )
        saved_server = read_config(ctx.config_dir).get(CONFIG_PC_SERVER, "")
        grid.add_row(
            "Remote PC server",
            saved_server or "none saved",
        )
        ctx.console.print(grid)

        if not ctx.prompter.interactive:
            wait_back(ctx)
            return

        options = [
            Option(
                "setup",
                "Environment doctor & setup",
                "check or repair Docker, database, proxies & default sandbox image",
                section="INFRASTRUCTURE",
            ),
            Option(
                "pc",
                "Remote server → local PC bridge",
                "tunnel shared-server DB so heavy Docker runs execute on this PC",
                section="INFRASTRUCTURE",
            ),
            Option(
                "cost",
                "Cost report",
                "monthly and all-time spend & token breakdown by agent and model",
                section="OBSERVABILITY & INTEGRATIONS",
            ),
            Option(
                "status",
                "Full system status card",
                "database, active models, branch prefix, spend & waiting counts",
                section="OBSERVABILITY & INTEGRATIONS",
            ),
            Option(
                "clickup",
                "ClickUp integration",
                "verify ClickUp folder/statuses and sync one or all workflows",
                section="OBSERVABILITY & INTEGRATIONS",
                badge="● active" if cu.enabled else "",
                badge_style="fg:ansigreen bold",
            ),
        ]
        if _demo_available():
            options.append(
                Option(
                    "demo",
                    "Developer agent playground",
                    "re-run and diff individual agents on saved inputs (dev-only)",
                    section="DEVELOPER TOOLS",
                )
            )
        options.append(Option("back", "Back to the main menu", section="NAVIGATION"))

        try:
            choice = ctx.prompter.select("", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice.startswith("/"):
            run_command(ctx, choice)
            continue
        if choice == "setup":
            setup_screen(ctx)
        elif choice == "pc":
            pc_screen(ctx)
        elif choice == "cost":
            cost_screen(ctx)
        elif choice == "status":
            status_screen(ctx)
        elif choice == "clickup":
            clickup_screen(ctx)
        elif choice == "demo":
            demo_screen(ctx)
