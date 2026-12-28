"""Toggles & Settings Control Center: session switches, feature toggles, models, keys & policies."""

from __future__ import annotations

import os
from pathlib import Path

from rich.table import Table
from rich.text import Text

from gtaf_factory.cli import __version__
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.env_file import (
    EnvFileError,
    EnvKey,
    apply,
    effective_bool,
    effective_value,
    keys_in_category,
    read_values,
    reload_runtime_settings,
)
from gtaf_factory.cli.identity import ActorError
from gtaf_factory.cli.settings import (
    ENV_ACTOR,
    ENV_TIMEZONE,
    InvalidTimezoneError,
    config_dir,
    resolve_timezone,
)
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.theme import minimal_panel
from gtaf_factory.factory_common.home import env_file_path


def _env_path() -> Path:
    return env_file_path().resolve()


def show_info(ctx: CliContext) -> None:
    """Session summary table printed at the top of Toggles & settings."""
    table = Table.grid(padding=(0, 2))
    table.add_column(style="muted", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("Version", __version__)
    table.add_row("You", f"{ctx.actor.actor_id}  (from {ctx.actor.source})")
    table.add_row("Config file", str(ctx.config_dir or config_dir()))
    mode_style = "ok" if ctx.options.push_mode == "live push" else "warn"
    table.add_row("Push mode", Text(ctx.options.push_mode, style=mode_style))
    table.add_row(
        "Design approval", "on (you decide each design)" if ctx.design_approval else "off"
    )
    if ctx.local_copies is not None:
        table.add_row("Local copies", "on (local_copies/, one per repository and branch)")
    elif ctx.local_copy_off_reason:
        table.add_row("Local copies", f"off: {ctx.local_copy_off_reason}")
    else:
        table.add_row("Local copies", "off")
    table.add_row("Time zone", "system local time" if ctx.zone is None else str(ctx.zone))
    table.add_row("Output", "plain" if ctx.plain else "rich")
    table.add_row("Debug", "on (tracebacks shown)" if ctx.options.debug else "off")
    ctx.console.print(table)


def _badge_for_bool(enabled: bool) -> tuple[str, str]:
    if enabled:
        return "● ON ", "fg:ansigreen bold"
    return "◌ off", "fg:ansibrightblack"


def _edit_identity_and_zone(ctx: CliContext) -> None:
    begin_screen(ctx, "Toggles & settings", "Identity & timezone")
    ctx.console.print(
        Text(
            f"Current actor: {ctx.actor.actor_id} ({ctx.actor.source})\n"
            f"Current timezone: {'system local time' if ctx.zone is None else ctx.zone}",
            style="muted",
        )
    )
    options = [
        Option(
            "actor",
            "Change actor identity",
            f"saved in config (overrides default, below {ENV_ACTOR})",
        ),
        Option(
            "zone", "Change display timezone", f"used for monthly spend cutoffs ({ENV_TIMEZONE})"
        ),
        Option("back", "Back"),
    ]
    try:
        choice = ctx.prompter.select("", options, default=2)
    except KeyboardInterrupt:
        return
    if choice == "actor":
        try:
            entered = ctx.prompter.text(
                "Your name or email (recorded on decisions)",
                default=ctx.actor.actor_id,
                commands=False,
            )
            ctx.set_actor(entered)
            ctx.console.print(f"{ctx.glyphs.ok} Actor set to {ctx.actor.actor_id}.", style="ok")
        except (KeyboardInterrupt, ActorError) as exc:
            if isinstance(exc, ActorError):
                ctx.console.print(str(exc), style="err", markup=False)
    elif choice == "zone":
        try:
            entered = ctx.prompter.text(
                "IANA timezone (e.g. UTC, Asia/Dhaka, Europe/London; empty = system local)",
                default="" if ctx.zone is None else str(ctx.zone),
                commands=False,
            )
            ctx.zone = resolve_timezone(entered)
            ctx.console.print(
                f"{ctx.glyphs.ok} Timezone set to {'system local time' if ctx.zone is None else ctx.zone}.",
                style="ok",
            )
        except (KeyboardInterrupt, InvalidTimezoneError) as exc:
            if isinstance(exc, InvalidTimezoneError):
                ctx.console.print(str(exc), style="err", markup=False)


def _apply_env_update(ctx: CliContext, path: Path, key: EnvKey, new_value: str) -> None:
    try:
        changed = apply(path, {key.name: new_value})
    except EnvFileError as exc:
        ctx.console.print(f"{ctx.glyphs.failed} Not saved: {exc}", style="err", markup=False)
        return
    if not changed:
        return
    reload_runtime_settings(ctx, path)
    if os.environ.get(key.name):
        ctx.console.print(
            f"Saved to {path.name}, Note: {key.name} is also set in process environment.",
            style="warn",
            markup=False,
        )


def _edit_key(ctx: CliContext, path: Path, key: EnvKey, values: dict[str, str]) -> None:
    """Interactive editor for a single ``EnvKey``: 1-key flip for bool, menu for choice, prompt for text/secret."""
    if key.kind == "bool":
        flipped = "false" if effective_bool(key, values) else "true"
        _apply_env_update(ctx, path, key, flipped)
        return

    if key.kind == "choice":
        current = effective_value(key, values)
        options = [
            Option(
                c,
                c,
                badge="● active" if c == current else "",
                badge_style="fg:ansigreen bold",
            )
            for c in key.choices
        ] + [Option("back", "Cancel")]
        idx = next((i for i, c in enumerate(key.choices) if c == current), 0)
        try:
            chosen = ctx.prompter.select(f"{key.name} — {key.description}", options, default=idx)
        except KeyboardInterrupt:
            return
        if chosen in key.choices:
            _apply_env_update(ctx, path, key, chosen)
        return

    try:
        if key.secret:
            raw = ctx.prompter.secret(f"New {key.name} (hidden; empty cancels)").strip()
            if not raw:
                return
            if not ctx.prompter.confirm(f"Write new secret {key.name} to {path.name}?"):
                return
            _apply_env_update(ctx, path, key, raw)
            return

        current = values.get(key.name, "") or key.default
        raw = ctx.prompter.text(
            f"{key.name} ({key.description})",
            default=current,
            commands=False,
        ).strip()
        _apply_env_update(ctx, path, key, raw)
    except KeyboardInterrupt:
        return


def category_settings_screen(
    ctx: CliContext, category: str, title: str, *, path: Path | None = None
) -> None:
    """Interactive toggle & value editor for one settings category."""
    target_path = path or _env_path()
    keys = keys_in_category(category)
    by_name = {k.name: k for k in keys}
    while True:
        begin_screen(ctx, "Toggles & settings", title)
        values = read_values(target_path)
        ctx.console.print(
            Text(
                f"Settings file: {target_path}  ·  Space or Enter toggles switches immediately.",
                style="muted",
            )
        )
        if not ctx.prompter.interactive:
            wait_back(ctx)
            return
        options: list[Option] = []
        for k in keys:
            if k.kind == "bool":
                badge, b_style = _badge_for_bool(effective_bool(k, values))
            elif k.secret:
                is_set = bool(values.get(k.name) or os.environ.get(k.name))
                badge = "● set" if is_set else "◌ unset"
                b_style = "fg:ansigreen" if is_set else "fg:ansibrightblack"
            elif k.kind == "choice":
                badge = f"[{effective_value(k, values)} ▾]"
                b_style = "fg:ansicyan"
            else:
                shown = effective_value(k, values) or "empty"
                if len(shown) > 22:
                    shown = shown[:19] + "..."
                badge = f"[{shown}]"
                b_style = "fg:ansicyan"
            options.append(
                Option(
                    k.name,
                    k.name,
                    k.description,
                    badge=badge,
                    badge_style=b_style,
                )
            )
        options.append(Option("back", "Back"))
        try:
            choice = ctx.prompter.select(
                "",
                options,
                default=0,
                allow_space=True,
                hint="↑↓ navigate · Space/Enter toggle or edit · Esc back · / command palette",
            )
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice.startswith("/"):
            run_command(ctx, choice)
            continue
        chosen_key = by_name.get(choice)
        if chosen_key is not None:
            _edit_key(ctx, target_path, chosen_key, values)


def policy_inspector_screen(ctx: CliContext) -> None:
    """Read-only view of the active security, sandbox, branch, and retry policies."""
    begin_screen(ctx, "Toggles & settings", "Security & policy inspector")
    try:
        policy = ctx.policy_factory()
        baseline = policy.sandbox_baseline()
        eng_retry = policy.engineering_retry()
        loop = policy.review_loop()
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="muted", no_wrap=True)
        grid.add_column(overflow="fold")
        grid.add_row("Policy directory", str(policy.directory))
        grid.add_row("Policy hash", policy.policy_hash[:16] + "...")
        grid.add_row("Bot branch prefix", f"{policy.branch_prefix}*")
        grid.add_row(
            "Protected branches",
            ", ".join(sorted(policy.effective_protected_branches)),
        )
        grid.add_row("Allowed MR targets", ", ".join(policy.allowed_mr_targets))
        grid.add_row(
            "Sandbox isolation",
            f"network={baseline.default_network_mode} · memory={baseline.memory} "
            f"(ceiling {baseline.memory_ceiling}) · cpus={baseline.cpus}",
        )
        grid.add_row(
            "Review & resume bounds",
            f"max {loop.max_engineering_iterations} engineering iterations · "
            f"max {eng_retry.max_resumes} resumes",
        )
        ctx.console.print(
            minimal_panel(
                grid,
                title=Text("Enforced Governance Policy (Read-Only)", style="brand"),
                border_style="accent",
            )
        )
        ctx.console.print(
            "Security and sandbox boundaries live in policies/*.yaml and cannot be weakened from "
            "the CLI.",
            style="muted",
            markup=False,
        )
    except Exception as exc:  # noqa: BLE001
        ctx.console.print(f"Could not read policy engine: {exc}", style="err", markup=False)
    wait_back(ctx, "Back")


def settings_menu(ctx: CliContext) -> None:
    """Toggles & Settings Control Center."""
    while True:
        begin_screen(ctx, "Settings / info")
        show_info(ctx)
        if not ctx.prompter.interactive:
            wait_back(ctx)
            return

        enabled = ctx.options.allow_push
        push_badge, push_style = (
            ("● LIVE", "fg:ansigreen bold")
            if enabled
            else (
                ("● FIXTURE", "fg:ansicyan")
                if ctx.options.local_fixture
                else ("◌ dry run", "fg:ansiyellow")
            )
        )
        dg_badge, dg_style = _badge_for_bool(ctx.design_approval)
        dbg_badge, dbg_style = _badge_for_bool(ctx.options.debug)
        fix_badge, fix_style = _badge_for_bool(ctx.options.local_fixture)

        options: list[Option] = []
        if not ctx.options.local_fixture:
            options.append(
                Option(
                    "off" if enabled else "on",
                    "Turn push off for this session"
                    if enabled
                    else "Turn push on for this session",
                    "stops anything from being pushed"
                    if enabled
                    else "Engineering, CI, Review and the Draft MR need it",
                    section="SESSION CONTROLS",
                    badge=push_badge,
                    badge_style=push_style,
                )
            )
        options += [
            Option(
                "design_gate",
                "Design approval gate",
                "pause after Design agent so you approve, revise or reject",
                section="SESSION CONTROLS",
                badge=dg_badge,
                badge_style=dg_style,
            ),
            Option(
                "debug",
                "Debug mode",
                "show full tracebacks and error details in this session",
                section="SESSION CONTROLS",
                badge=dbg_badge,
                badge_style=dbg_style,
            ),
            Option(
                "fixture",
                "Local fixture repository mode",
                "work on a local bare git repo instead of GitLab",
                section="SESSION CONTROLS",
                badge=fix_badge,
                badge_style=fix_style,
            ),
            Option(
                "identity",
                "Actor identity & timezone",
                f"{ctx.actor.actor_id} · {'local time' if ctx.zone is None else ctx.zone}",
                section="SESSION CONTROLS",
            ),
            Option(
                "cat_pipeline",
                "Pipeline & agent toggles",
                "investigation, repo profiling, auto-setup, reviewer policy, network wait",
                section="FEATURE TOGGLES & CONFIG (.env)",
            ),
            Option(
                "cat_preview",
                "Local copies, live app & visual review",
                "local_copies/, live sandbox dev server, UI screenshot checks",
                section="FEATURE TOGGLES & CONFIG (.env)",
            ),
            Option(
                "cat_self_improve",
                "Self-improvement & judge toggles",
                "post-workflow grading, background worker, trigger mode & cost limit",
                section="FEATURE TOGGLES & CONFIG (.env)",
            ),
            Option(
                "cat_models",
                "Models, API keys & timeouts",
                "PM/Design, OpenCode, Reviewer, Vision models, timeouts & masked keys",
                section="FEATURE TOGGLES & CONFIG (.env)",
            ),
        ]
        if ctx.targets is not None:
            options += [
                Option(
                    "repos",
                    "Repositories and credentials",
                    "saved GitLab connections, token verification & rotation",
                    section="REPOSITORIES & INTEGRATIONS",
                ),
                Option(
                    "env",
                    "Default GitLab repository (.env)",
                    "GitLab URL, default target project, base branch & bot tokens",
                    section="REPOSITORIES & INTEGRATIONS",
                ),
            ]
        options += [
            Option(
                "cat_integrations",
                "ClickUp & Factory repo settings",
                "ClickUp token/folder & Factory self-improvement MR target",
                section="REPOSITORIES & INTEGRATIONS",
            ),
            Option(
                "policy",
                "Security & policy inspector",
                "read-only view of sandbox isolation, branch rules & retry limits",
                section="GOVERNANCE",
            ),
            Option("back", "Back to the main menu", section="GOVERNANCE"),
        ]

        try:
            choice = ctx.prompter.select(
                "",
                options,
                default=len(options) - 1,
                allow_space=True,
                hint="↑↓ navigate · Space/Enter toggle or open · Esc back · / command palette",
            )
            if choice == "on":
                ctx.console.print(
                    "With push on, Engineering, CI, Review and the Draft MR may push a new "
                    "ai-factory/... branch to the configured GitLab project and open a Draft "
                    "merge request. Protected branches are never pushed to, and nothing is ever "
                    "merged.",
                    style="warn",
                    markup=False,
                )
                if ctx.prompter.confirm("Turn push on for this session?"):
                    ctx.enable_push()
            elif choice == "off":
                ctx.disable_push()
            elif choice == "design_gate":
                ctx.set_design_approval(not ctx.design_approval)
            elif choice == "debug":
                ctx.set_debug(not ctx.options.debug)
            elif choice == "fixture":
                ctx.set_local_fixture(not ctx.options.local_fixture)
            elif choice == "identity":
                _edit_identity_and_zone(ctx)
            elif choice == "cat_pipeline":
                category_settings_screen(ctx, "pipeline", "Pipeline & agent toggles")
            elif choice == "cat_preview":
                category_settings_screen(ctx, "preview", "Local copies, live app & visual review")
            elif choice == "cat_self_improve":
                category_settings_screen(ctx, "self_improve", "Self-improvement & judge toggles")
            elif choice == "cat_models":
                category_settings_screen(ctx, "models", "Models, API keys & timeouts")
            elif choice == "repos":
                from gtaf_factory.cli.screens.repos import repositories_menu

                repositories_menu(ctx)
            elif choice == "env":
                category_settings_screen(ctx, "gitlab", "Default GitLab repository (.env)")
            elif choice == "cat_integrations":
                category_settings_screen(ctx, "integrations", "ClickUp & Factory repo settings")
            elif choice == "policy":
                policy_inspector_screen(ctx)
            elif choice.startswith("/"):
                run_command(ctx, choice)
            else:
                return
        except KeyboardInterrupt:
            return
