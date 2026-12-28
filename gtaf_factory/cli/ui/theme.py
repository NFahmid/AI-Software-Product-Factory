"""Colour theme, minimalist table/panel builders, and human-friendly state badges.

Rich honours ``NO_COLOR`` by itself. ``--plain`` (and any stdout that is not a terminal) turns
colour, animation and symbols off: output is then ordinary lines a log or a pipe can hold.
"""

from __future__ import annotations

import sys
from typing import TextIO

from rich import box
from rich.console import Console, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.theme import Theme

from gtaf_factory.cli.format import UNICODE_GLYPHS, Glyphs

THEME = Theme(
    {
        "brand": "bold cyan",
        "accent": "cyan",
        "ok": "green",
        "warn": "yellow",
        "err": "bold red",
        "muted": "dim",
        "key": "bold",
        "stream": "dim",
        "section": "bold dim",
        "pill.ok": "bold green",
        "pill.warn": "bold yellow",
        "pill.err": "bold red",
        "pill.muted": "dim",
    }
)

#: Narrower than this and the tables stop being readable; Rich wraps, we do not go below it.
MIN_WIDTH = 80

_HUMAN_STATE_LABELS: dict[str, tuple[str, str, str]] = {
    "NEW": ("New", "muted", "pending"),
    "PM_RUNNING": ("PM running", "accent", "running"),
    "AWAITING_PRODUCT_APPROVAL": ("Awaiting story approval", "warn", "running"),
    "PRODUCT_REJECTED": ("Story rejected", "muted", "pending"),
    "APPROVED_FOR_DESIGN": ("Queued for design", "accent", "running"),
    "DESIGN_RUNNING": ("Design running", "accent", "running"),
    "DESIGN_COMPLETE": ("Awaiting design approval", "warn", "running"),
    "READY_FOR_IMPLEMENTATION": ("Ready for engineering", "accent", "running"),
    "ENGINEERING_RUNNING": ("Engineering", "accent", "running"),
    "CHANGES_REQUIRED": ("Changes requested", "warn", "running"),
    "CI_RUNNING": ("CI checks", "accent", "running"),
    "REVIEW_RUNNING": ("In review", "accent", "running"),
    "REVIEW_PASSED": ("Creating Draft MR", "ok", "running"),
    "DRAFT_MR_CREATED": ("Draft MR ready", "ok", "ok"),
    "AWAITING_HUMAN_REVIEW": ("Awaiting human MR review", "ok", "ok"),
    "MR_MERGED": ("MR merged", "ok", "ok"),
    "MR_CLOSED": ("MR closed", "muted", "pending"),
    "HUMAN_INTERVENTION_REQUIRED": ("Needs human intervention", "err", "failed"),
    "FAILED": ("Failed", "err", "failed"),
    "CANCELLED": ("Cancelled", "muted", "pending"),
}


def state_badge(state: object, g: Glyphs = UNICODE_GLYPHS) -> Text:
    """A concise, readable state pill with a semantic symbol."""
    raw = getattr(state, "value", str(state))
    label, style, glyph_kind = _HUMAN_STATE_LABELS.get(raw, (raw, "", "dot"))
    symbol = getattr(g, glyph_kind, g.dot)
    return Text(f"{symbol} {label}", style=style)


def minimal_table(
    *,
    title: str | Text | None = None,
    expand: bool = False,
    padding: tuple[int, int] = (0, 2),
) -> Table:
    """A borderless-sides table with a clean rule under the column headers."""
    return Table(
        title=title,
        title_justify="left",
        title_style="key",
        box=box.SIMPLE_HEAD,
        header_style="muted",
        padding=padding,
        collapse_padding=True,
        pad_edge=False,
        expand=expand,
    )


def minimal_panel(
    body: RenderableType,
    *,
    title: Text | str | None = None,
    subtitle: Text | str | None = None,
    border_style: str = "muted",
    padding: tuple[int, int] = (0, 1),
) -> Panel:
    """A rounded, understated container panel."""
    return Panel(
        body,
        title=title,
        subtitle=subtitle,
        title_align="left",
        subtitle_align="right",
        border_style=border_style,
        box=box.ROUNDED,
        padding=padding,
    )


def is_plain(requested: bool, stream: TextIO | None = None) -> bool:
    """Plain output was asked for, or the output is not a terminal."""
    out = stream if stream is not None else sys.stdout
    return requested or not out.isatty()


def make_console(
    *, plain: bool = False, file: TextIO | None = None, width: int | None = None
) -> Console:
    """The console every screen writes to."""
    if plain:
        return Console(
            file=file,
            theme=THEME,
            no_color=True,
            highlight=False,
            emoji=False,
            force_terminal=False,
            width=width,
        )
    return Console(file=file, theme=THEME, highlight=False, width=width)
