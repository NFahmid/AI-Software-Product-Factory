"""Workspace & Stacks hub: target repositories, local clones/live preview, and sandbox stacks."""

from __future__ import annotations

from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.screens.local_copies import local_copies_screen
from gtaf_factory.cli.screens.repos import quick_switch_repo, repositories_menu
from gtaf_factory.cli.screens.stacks import stacks_screen
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.stacks import get_registry


def _summary(ctx: CliContext) -> Table:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(overflow="fold")
    target = (
        "local fixture repository"
        if ctx.options.local_fixture
        else (ctx.targets.target.describe() if ctx.targets is not None else "from .env")
    )
    grid.add_row("Active repository", Text(target, style="key"))
    if ctx.local_copies is not None:
        grid.add_row("Local copies", Text("enabled", style="ok"))
    elif ctx.local_copy_off_reason:
        grid.add_row("Local copies", Text(f"off ({ctx.local_copy_off_reason})", style="warn"))
    else:
        grid.add_row("Local copies", Text("off (enable in Toggles & settings)", style="muted"))
    live_on = bool(ctx.settings.local_preview_app_enabled)
    grid.add_row(
        "Live app preview",
        Text(
            "enabled" if live_on else "off (enable in Toggles & settings)",
            style="ok" if live_on else "muted",
        ),
    )
    toolchains = len(get_registry().toolchains)
    grid.add_row("Sandbox stacks", f"{toolchains} supported toolchains")
    return grid


def workspace_hub_screen(ctx: CliContext) -> None:
    """Unified Workspace & Stacks screen."""
    while True:
        begin_screen(ctx, "Workspace & stacks")
        ctx.console.print(_summary(ctx))
        if not ctx.prompter.interactive:
            wait_back(ctx)
            return
        options: list[Option] = []
        if ctx.targets is not None and not ctx.options.local_fixture:
            options += [
                Option(
                    "switch",
                    "Switch active repository",
                    "pick .env default, a saved repo, or connect a new one",
                    section="REPOSITORIES",
                ),
                Option(
                    "repos",
                    "Repositories & credentials",
                    "verify or rotate tokens, push permissions, startup default",
                    section="REPOSITORIES",
                ),
            ]
        options += [
            Option(
                "copies",
                "Local copies & live app preview",
                "inspect clones, check out versions, run app live or compare in browser",
                section="LOCAL WORKSPACE",
            ),
            Option(
                "stacks",
                "Tech stacks & onboarding proposals",
                "toolchains built into the sandbox and recent stack proposals",
                section="SANDBOX",
            ),
            Option("back", "Back to the main menu", section="NAVIGATION"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice.startswith("/"):
            run_command(ctx, choice)
            continue
        if choice == "switch":
            quick_switch_repo(ctx)
        elif choice == "repos":
            repositories_menu(ctx)
        elif choice == "copies":
            local_copies_screen(ctx)
        elif choice == "stacks":
            stacks_screen(ctx)
