"""Rendering the "Files changed" view: a one-line summary, a file list, and a file's diff."""

from __future__ import annotations

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.changes import ChangedFile, ChangeSet
from gtaf_factory.cli.format import Glyphs

BAR_BLOCKS = 5
STATUS_STYLES = {"A": "ok", "M": "warn", "D": "err", "R": "accent"}
STATUS_WORDS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}


def plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def stats(additions: int, deletions: int) -> Text:
    text = Text()
    text.append(f"+{additions}", style="ok")
    text.append(" ")
    text.append(f"-{deletions}", style="err")
    return text


def summary_line(changes: ChangeSet, g: Glyphs, hint: str | None = None) -> Text:
    """The collapsed form: how much changed, in one line. ``hint`` says how to open it."""
    count = len(changes.files)
    text = Text()
    text.append(f"{g.arrow} Files changed  ", style="key")
    if not count:
        text.append("none recorded", style="muted")
        return text
    text.append(plural(count, "file"))
    text.append("  ")
    text.append_text(stats(changes.additions, changes.deletions))
    where = []
    if changes.iteration:
        where.append(f"iteration {changes.iteration}")
    if changes.commit:
        where.append(f"commit {changes.commit[:7]}")
    if where:
        text.append(f"  {g.dot} " + f" {g.dot} ".join(where), style="muted")
    if hint:
        text.append(f"  ({hint})", style="muted")
    return text


def _bar(additions: int, deletions: int, g: Glyphs) -> Text:
    """GitHub's five-square bar: green for the share of additions, red for deletions."""
    total = additions + deletions
    bar = Text()
    if not total:
        return bar
    green = round(BAR_BLOCKS * additions / total)
    if additions and not green:
        green = 1
    if deletions and green == BAR_BLOCKS:
        green = BAR_BLOCKS - 1
    bar.append(g.block * green, style="ok")
    bar.append(g.block * (BAR_BLOCKS - green), style="err")
    return bar


def file_table(changes: ChangeSet, g: Glyphs) -> RenderableType:
    """Every changed file with its status, path, +/- counts and bar, numbered for choosing."""
    table = Table(expand=False, show_edge=True)
    table.add_column("#", justify="right", style="muted")
    table.add_column("", no_wrap=True)
    table.add_column("File", overflow="fold")
    table.add_column("Changes", justify="right", no_wrap=True)
    table.add_column("", no_wrap=True)
    for index, f in enumerate(changes.files, start=1):
        path = Text(f.path)
        if f.old_path and f.old_path != f.path:
            path.append(f"  (from {f.old_path})", style="muted")
        table.add_row(
            str(index),
            Text(f.letter, style=STATUS_STYLES.get(f.letter, "")),
            path,
            Text("binary", style="muted") if f.binary else stats(f.additions, f.deletions),
            _bar(f.additions, f.deletions, g),
        )
    title = Text.assemble(
        ("Files changed  ", "brand"),
        (plural(len(changes.files), "file"), ""),
        "  ",
        stats(changes.additions, changes.deletions),
    )
    where = []
    if changes.iteration:
        where.append(f"iteration {changes.iteration}")
    if changes.branch:
        where.append(changes.branch)
    if changes.commit:
        where.append(f"commit {changes.commit[:7]}")
    parts: list[RenderableType] = [title]
    if where:
        parts.append(Text(f" {g.dot} ".join(where), style="muted"))
    parts.append(table)
    return Group(*parts)


def diff_panel(
    f: ChangedFile,
    text: str,
    remaining: int,
    g: Glyphs,
    plain: bool = False,
    continued: bool = False,
) -> RenderableType:
    """One file's diff (the part shown so far), with a note when more lines are not shown."""
    title = Text.assemble(
        (f"{f.letter} ", STATUS_STYLES.get(f.letter, "")),
        (f.path, "key"),
        "  ",
        stats(f.additions, f.deletions),
        ("  (continued)" if continued else "", "muted"),
    )
    body: RenderableType = (
        Text(text)
        if plain
        else Syntax(text, "diff", theme="ansi_dark", word_wrap=True, background_color="default")
    )
    parts: list[RenderableType] = [body]
    if remaining:
        parts.append(
            Text(f"{g.ellipsis} {plural(remaining, 'more line')} not shown", style="muted")
        )
    if f.patch_truncated:
        parts.append(Text("The diff itself was cut short when it was stored.", style="warn"))
    return Panel(Group(*parts), title=title, title_align="left", border_style="accent")
