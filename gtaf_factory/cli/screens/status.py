"""``/status``: the start-up header, read fresh."""

from __future__ import annotations

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.info import collect_startup_info
from gtaf_factory.cli.ui.header import render_header


def show_status(ctx: CliContext) -> None:
    if ctx.plain:
        info = collect_startup_info(ctx)
    else:  # a slow database must not look like a frozen screen
        with ctx.console.status("Reading connections, models and spend...", spinner="dots"):
            info = collect_startup_info(ctx)
    ctx.console.print(render_header(info, ctx.glyphs))
