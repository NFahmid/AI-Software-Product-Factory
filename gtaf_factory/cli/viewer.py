"""The review viewer from the CLI: starting it on first use, opening a workflow's page, stopping it.

The viewer is a local, read-only web page (``gtaf_factory.factory_common.review_viewer``). It is started lazily,
inside this process, the first time something asks for it: the first iteration of a workflow that
has a local copy (interactive sessions only), the workflow screen, the Local copies menu or
``/viewer``. It lives as long as the CLI does. A failure to start it is one line; nothing else
depends on it.
"""

from __future__ import annotations

import uuid
from typing import Any

from rich.text import Text

from gtaf_factory.cli import desktop_open
from gtaf_factory.cli.changes import ChangedFile
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.screens.changes import changesets, fetch_patches
from gtaf_factory.orchestrator.local_copies.diffs import (
    DiffFile,
    DiffUnavailable,
    FilesResult,
    PatchResult,
)

MAX_STORED_CACHE = 16
Patches = tuple[dict[str, tuple[str, bool]], str | None]


def open_in_browser(url: str) -> bool:
    """Open ``url`` with the browser detached from this terminal (see ``cli.desktop_open``)."""
    return desktop_open.open_url(url)


def viewer_available(ctx: CliContext) -> bool:
    return ctx.viewer is not None or ctx.viewer_factory is not None


def viewer_server(ctx: CliContext) -> Any:
    """The running viewer, starting it when it is not. ``None`` (after one line saying why) when
    this session has no viewer or it cannot start."""
    if ctx.viewer is not None:
        return ctx.viewer
    if ctx.viewer_factory is None:
        ctx.console.print(Text("The review viewer is not available in this session.", style="warn"))
        return None
    try:
        server = ctx.viewer_factory()
        server.start()
    except Exception as exc:  # noqa: BLE001 - one line; the workflow goes on
        ctx.console.print(
            Text(
                f"The review viewer could not start: {type(exc).__name__}: {exc}"[:240],
                style="warn",
            )
        )
        return None
    ctx.viewer = server
    return server


def stop_viewer(ctx: CliContext) -> None:
    server, ctx.viewer = ctx.viewer, None
    if server is not None:
        try:
            server.stop()
        except Exception:  # noqa: BLE001 - shutting down must not fail
            pass


def _present(ctx: CliContext, label: str, url: str, *, open_browser: bool) -> None:
    opened = ctx.open_url(url) if open_browser else False
    ctx.console.print(
        Text.assemble((f"{label}: ", "muted"), (url, "accent")),
        soft_wrap=True,
    )
    if open_browser and not opened:
        ctx.console.print(Text("Could not open a browser; copy the link above.", style="muted"))


def open_workflow_viewer(
    ctx: CliContext, workflow_id: uuid.UUID, *, open_browser: bool = True
) -> str | None:
    """Show where a workflow's page is (and open it). Returns the URL, or None."""
    server = viewer_server(ctx)
    if server is None:
        return None
    url: str = server.url_for(workflow_id)
    ctx.viewer_opened.add(workflow_id)
    _present(ctx, "Review viewer", url, open_browser=open_browser)
    return url


def open_compare_viewer(
    ctx: CliContext, older: uuid.UUID, newer: uuid.UUID, *, open_browser: bool = True
) -> str | None:
    server = viewer_server(ctx)
    if server is None:
        return None
    url: str = server.compare_url(older, newer)
    _present(ctx, "Version comparison", url, open_browser=open_browser)
    return url


def offer_viewer_once(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """After a workflow's first iteration: open its page once per CLI session. Never in a session
    without a terminal, and never twice for the same workflow."""
    if workflow_id in ctx.viewer_opened or not ctx.prompter.interactive:
        return
    if not viewer_available(ctx):
        return
    open_workflow_viewer(ctx, workflow_id)


class StoredDiffs:
    """What the viewer can show for a workflow without a local copy: the file list every engineering
    run stores, and the patch text from the run's kept patch or the pushed branch (read-only)."""

    def __init__(self, ctx: CliContext) -> None:
        self._ctx = ctx
        self._cache: dict[
            tuple[uuid.UUID, str | None], tuple[dict[str, tuple[str, bool]], str | None]
        ] = {}

    def _changes(self, workflow_id: uuid.UUID, iteration: int):  # type: ignore[no-untyped-def]
        return next(
            (cs for cs in changesets(self._ctx, workflow_id) if cs.iteration == iteration), None
        )

    @staticmethod
    def _file(file: ChangedFile) -> DiffFile:
        return DiffFile(
            path=file.path,
            status=file.status,
            additions=file.additions,
            deletions=file.deletions,
            old_path=file.old_path,
            binary=file.binary,
        )

    def files(self, workflow_id: uuid.UUID, iteration: int) -> FilesResult | None:
        changes = self._changes(workflow_id, iteration)
        if changes is None:
            return None
        return FilesResult(
            [self._file(f) for f in changes.files], "stored", "base", None, None, changes.commit
        )

    def patch(self, workflow_id: uuid.UUID, iteration: int, path: str) -> PatchResult | None:
        changes = self._changes(workflow_id, iteration)
        if changes is None or path not in {f.path for f in changes.files}:
            return None
        key = (workflow_id, changes.run_id)
        if key not in self._cache:
            result = fetch_patches(self._ctx, workflow_id, changes)
            if len(self._cache) >= MAX_STORED_CACHE:
                self._cache.clear()
            if not result[0]:
                raise DiffUnavailable(result[1] or "the diff text could not be read")
            self._cache[key] = result  # only a successful read is worth keeping
        patches, note = self._cache[key]
        found = patches.get(path)
        if found is None:
            return None
        return PatchResult(found[0], found[1], "stored", note)
