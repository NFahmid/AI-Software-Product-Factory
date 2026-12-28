"""The "Files changed" view of a workflow: what the engineering agent changed, like a merge
request's changes tab. Collapsed by default: a one-line summary, then the file list, then a file's
diff only when you open it (a page of lines at a time, with "show more").

The file list comes from what each engineering run stored. A file's diff text is fetched on demand,
once per view: from the patch kept with a failed run, else from the pushed branch through the
read-only diff source the Reviewer uses. If that is not possible the list is still shown and the
view says why the text is missing.
"""

from __future__ import annotations

import uuid

from gtaf_factory.cli.changes import (
    ChangedFile,
    ChangeSet,
    changeset_from_run,
    parse_patch,
    slice_lines,
    strip_headers,
    with_patches,
)
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.errors import describe_error
from gtaf_factory.cli.stages import engineering_runs, stored_patch
from gtaf_factory.cli.ui.changes import diff_panel, file_table
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back, workflow_label
from gtaf_factory.cli.wiring import delivery_kwargs
from gtaf_factory.factory_common.redaction import scrub

PAGE_LINES = 60
EXPAND_ALL_LINES = 25
MAX_DIFF_BYTES = 200_000


def changesets(ctx: CliContext, workflow_id: uuid.UUID) -> list[ChangeSet]:
    """The change set of every engineering run that changed files, oldest first."""
    with ctx.session() as db:
        runs = engineering_runs(db, workflow_id)
    return [cs for cs in (changeset_from_run(content) for _, content in runs) if cs.files]


def latest_changes(ctx: CliContext, workflow_id: uuid.UUID) -> ChangeSet | None:
    found = changesets(ctx, workflow_id)
    return found[-1] if found else None


def fetch_patches(
    ctx: CliContext, workflow_id: uuid.UUID, changes: ChangeSet
) -> tuple[dict[str, tuple[str, bool]], str | None]:
    """``(path -> (patch, truncated), note)``: the diff text of a run, or why it is unavailable."""
    with ctx.session() as db:
        kept = stored_patch(db, workflow_id, changes.run_id)
    if kept.strip():
        return parse_patch(kept), None
    factory = ctx.delivery_factory
    if factory is None:
        return {}, "The diff text is read from GitLab, which is not available in this session."
    try:
        with ctx.session() as db:
            stack = factory(db, **delivery_kwargs(ctx, db, workflow_id))
            if stack.diff_source is None:
                return {}, "This session has no way to read the diff from GitLab."
            run = next(
                (
                    art
                    for art, c in engineering_runs(db, workflow_id)
                    if c.get("run_id") == changes.run_id
                ),
                None,
            )
            if run is None:
                return {}, "The engineering run behind this change is no longer stored."
            result = stack.diff_source.get_diff(workflow_id, run, MAX_DIFF_BYTES)
    except Exception as exc:  # noqa: BLE001 - shown as a note; the file list still works
        friendly = describe_error(exc)
        return {}, scrub(f"{friendly.headline} {exc}")[:300]
    return {f.path: (strip_headers(f.patch), f.patch_truncated) for f in result.files}, None


class _View:
    """One run's change set, with its diff text fetched the first time a file is opened."""

    def __init__(self, ctx: CliContext, workflow_id: uuid.UUID, changes: ChangeSet) -> None:
        self.ctx, self.workflow_id = ctx, workflow_id
        self.changes = changes
        self.note: str | None = None
        self._fetched = False

    def ensure_patches(self) -> None:
        if self._fetched:
            return
        self._fetched = True
        if self.ctx.plain:
            patches, self.note = fetch_patches(self.ctx, self.workflow_id, self.changes)
        else:
            with self.ctx.console.status("Reading the diff...", spinner="dots"):
                patches, self.note = fetch_patches(self.ctx, self.workflow_id, self.changes)
        self.changes = with_patches(self.changes, patches)

    def file(self, index: int) -> ChangedFile:
        return self.changes.files[index]


def _show_file(view: _View, index: int, size: int = PAGE_LINES) -> None:
    """One file's diff, a page at a time; "show more" continues where it stopped."""
    ctx = view.ctx
    view.ensure_patches()
    f = view.file(index)
    if f.binary:
        ctx.console.print(
            f"{f.path}: a binary file; there is no text to show.", style="muted", markup=False
        )
        return
    if f.patch is None:
        reason = view.note or "The diff for this file is not available."
        ctx.console.print(f"{f.path}: {reason}", style="warn", markup=False)
        return
    start = 0
    while True:
        text, remaining = slice_lines(f.patch, start, size)
        ctx.console.print(
            diff_panel(f, text, remaining, ctx.glyphs, plain=ctx.plain, continued=start > 0)
        )
        start += size
        if not remaining:
            return
        try:
            choice = ctx.prompter.select(
                f"{f.path}",
                [
                    Option("more", f"Show {min(size, remaining)} more lines", f"{remaining} left"),
                    Option("rest", "Show the rest"),
                    Option("back", "Back to the files"),
                ],
                default=2,
            )
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice == "rest":
            size = remaining
        elif choice.startswith("/"):
            run_command(ctx, choice)
            return


def _choose(ctx: CliContext, found: list[ChangeSet], current: ChangeSet) -> ChangeSet:
    options = [
        Option(
            str(i),
            f"Iteration {cs.iteration}: {len(cs.files)} files",
            f"+{cs.additions} -{cs.deletions}" + (f"  commit {cs.commit[:7]}" if cs.commit else ""),
        )
        for i, cs in enumerate(found)
    ]
    choice = ctx.prompter.select("Which iteration?", options, default=found.index(current))
    return found[int(choice)] if choice.isdigit() else current


def show_changes(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """The Files changed screen for a workflow (the latest iteration first).

    The file list is the screen. A file's diff replaces it on a clean screen of its own, with the
    list of files still below as the menu; "Back" leaves the view.
    """
    found = changesets(ctx, workflow_id)
    label = workflow_label(ctx, workflow_id)
    if not found:
        begin_screen(ctx, label, "Files changed")
        ctx.console.print(
            "The engineering agent has not changed any files in this workflow yet.", style="muted"
        )
        wait_back(ctx, "Back")
        return
    view = _View(ctx, workflow_id, found[-1])
    redraw = True
    try:
        while True:
            if redraw:
                begin_screen(ctx, label, "Files changed")
                ctx.console.print(file_table(view.changes, ctx.glyphs))
            files = view.changes.files
            options: list[Option] = [
                Option(
                    str(i),
                    f"{f.letter}  {f.path}",
                    "binary" if f.binary else f"+{f.additions} -{f.deletions}",
                )
                for i, f in enumerate(files)
            ]
            options.append(
                Option("all", "Expand all files", f"first {EXPAND_ALL_LINES} lines each")
            )
            if len(found) > 1:
                options.append(Option("iteration", "Another iteration..."))
            options.append(Option("back", "Back"))
            choice = ctx.prompter.select("Open a file", options, default=len(options) - 1)
            if choice == "back":
                return
            redraw = False  # a file's diff stays on screen, with this menu below it
            if choice.startswith("/"):
                run_command(ctx, choice)
            elif choice == "all":
                begin_screen(ctx, label, "Files changed", "all files")
                for i in range(len(files)):
                    _show_file_first_page(view, i)
            elif choice == "iteration":
                chosen = _choose(
                    ctx,
                    found,
                    next((c for c in found if c.run_id == view.changes.run_id), found[-1]),
                )
                view = _View(ctx, workflow_id, chosen)
                redraw = True
            elif choice.isdigit():
                begin_screen(ctx, label, "Files changed", view.file(int(choice)).path)
                _show_file(view, int(choice))
    except KeyboardInterrupt:
        return


def _show_file_first_page(view: _View, index: int) -> None:
    """For "expand all": a short preview of each file, without stopping to ask."""
    ctx = view.ctx
    view.ensure_patches()
    f = view.file(index)
    if f.patch is None or f.binary:
        ctx.console.print(
            f"{f.path}: " + ("a binary file." if f.binary else (view.note or "no diff available.")),
            style="muted",
            markup=False,
        )
        return
    text, remaining = slice_lines(f.patch, 0, EXPAND_ALL_LINES)
    ctx.console.print(diff_panel(f, text, remaining, ctx.glyphs, plain=ctx.plain))


__all__ = ["changesets", "fetch_patches", "latest_changes", "show_changes"]
