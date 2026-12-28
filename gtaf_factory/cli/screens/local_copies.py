"""The Local copies screens (main menu): the clones the agents worked on, and their versions.

* the list: repository, branch, folder, size, saved versions, last used, in use / missing;
* a copy: update it, open its folder, see its versions, discard edits in it, delete it;
* a version: details, check it out into the copy's working tree, delete it, open its Draft MR;
* clean up: forget copies whose folder is gone and remove leftovers.

Everything that deletes asks first and says exactly what goes (LC-64); deleting never touches the
remote branch or the Draft MR. Reconcile runs every time the list is drawn, so a folder removed by
hand shows as *missing*. Actions that change the working tree refuse while a workflow holds the
copy (the lock) or while the person's own edits are in it (never overwritten silently).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.text import Text

from gtaf_factory.cli import desktop_open
from gtaf_factory.cli.app_sessions import app_available, app_sessions
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.errors import describe_error
from gtaf_factory.cli.local_copy_tracker import display_path
from gtaf_factory.cli.ui.local_copies import (
    holder_text,
    render_copies,
    render_version_details,
    render_versions,
)
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.viewer import open_compare_viewer, open_workflow_viewer, viewer_available
from gtaf_factory.orchestrator.local_copies.layout import dir_size, format_size
from gtaf_factory.orchestrator.local_copies.lock import CopyBusyError
from gtaf_factory.orchestrator.local_copies.models import (
    CopyInfo,
    LocalCopyError,
    LocalEditsError,
    VersionInfo,
)
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService

NOT_AFFECTED = "The branches and Draft MRs on GitLab are not affected."


def _say(ctx: CliContext, text: str, style: str = "muted") -> None:
    ctx.console.print(Text(text, style=style))


def _service(ctx: CliContext) -> LocalCopyService | None:
    if ctx.local_copies is None:
        return None
    try:
        return ctx.local_copies()
    except Exception as exc:  # noqa: BLE001 - shown as one line
        _say(ctx, f"Local copies are not available: {exc}", "err")
        return None


def _off(ctx: CliContext) -> None:
    reason = ctx.local_copy_off_reason
    _say(
        ctx,
        f"Local copies are off: {reason}."
        if reason
        else "Local copies are off (LOCAL_COPY_ENABLED).",
        "warn",
    )


def open_folder(path: Path) -> bool:
    """Open a folder in the system's file manager. False when it could not be done."""
    return desktop_open.open_folder(path)


def open_link(url: str) -> bool:
    return desktop_open.open_url(url)


def _attempt(ctx: CliContext, action: Callable[[], Any]) -> bool:
    """Run one action; explain what stopped it. True when it went through."""
    try:
        action()
        return True
    except CopyBusyError as busy:
        _say(ctx, f"{busy}. Try again when that workflow is done.", "warn")
    except LocalEditsError as edits:
        listing = ", ".join(edits.files[:5]) + (" ..." if len(edits.files) > 5 else "")
        _say(ctx, f"{edits}.", "warn")
        _say(
            ctx,
            f"Nothing was changed. Keep your edits (copy or commit them yourself) or use "
            f"'Discard my edits' first. ({listing})"
            if listing
            else "Nothing was changed.",
        )
    except LocalCopyError as err:
        _say(ctx, str(err), "warn")
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001 - one friendly line, details on --debug
        friendly = describe_error(exc, debug=ctx.options.debug)
        _say(ctx, f"{ctx.glyphs.failed} {friendly.headline} [{friendly.category}]", "err")
        if ctx.options.debug:
            _say(ctx, friendly.details)
    return False


def _confirm(ctx: CliContext, message: str) -> bool:
    try:
        return ctx.prompter.confirm(message)
    except (KeyboardInterrupt, EOFError):
        return False


def _select(ctx: CliContext, title: str, options: list[Option], default: int) -> str | None:
    """The key chosen, or None for Ctrl+C. A ``/command`` typed instead runs and returns ``""``."""
    try:
        choice = ctx.prompter.select(title, options, default=default)
    except (KeyboardInterrupt, EOFError):
        return None
    if choice.startswith("/"):
        run_command(ctx, choice)
        return ""
    return choice


# ----- the list ---------------------------------------------------------------------------------


def show_copies(ctx: CliContext) -> list[CopyInfo]:
    """Print the copies (what ``/copies`` shows, wherever you are)."""
    service = _service(ctx)
    if service is None:
        _off(ctx)
        return []
    copies = service.list_copies(with_sizes=True)
    if not copies:
        _say(ctx, "No local copies yet. One is made when a workflow reaches engineering.")
        return []
    ctx.console.print(render_copies(copies, ctx.clock(), ctx.glyphs))
    _say(ctx, f"Folder: {display_path(service.root)}  ·  total {format_size(service.total_size())}")
    return copies


def local_copies_screen(ctx: CliContext) -> None:
    """The Local copies screen: stays until you go back."""
    service = _service(ctx)
    redraw = True
    while True:
        if redraw:
            begin_screen(ctx, "Local copies")
            if service is None:
                _off(ctx)
                wait_back(ctx)
                return
            copies = show_copies(ctx)
        assert service is not None
        redraw = True
        options = [
            Option(f"copy:{c.copy_id}", f"{c.project_path} @ {c.base_branch}", c.folder)
            for c in copies
        ]
        if copies:
            options.append(Option("cleanup", "Clean up", "forget missing copies, remove leftovers"))
        options.append(Option("back", "Back to the main menu"))
        choice = _select(ctx, "Local copies", options, len(options) - 1)
        if choice is None or choice == "back":
            return
        if choice == "":
            redraw = False
        elif choice == "cleanup":
            _cleanup(ctx, service)
            redraw = False
        elif choice.startswith("copy:"):
            _copy_screen(ctx, service, uuid.UUID(choice.removeprefix("copy:")))


def _cleanup(ctx: CliContext, service: LocalCopyService) -> None:
    if not _confirm(
        ctx,
        "Forget copies whose folder is gone and remove files left by discarded versions? "
        "Nothing else is deleted.",
    ):
        return
    report = service.cleanup()
    _say(
        ctx,
        f"{ctx.glyphs.ok} Forgot {report.removed_missing} missing copy(ies), removed "
        f"{report.removed_leftovers} leftover(s). Local copies use "
        f"{format_size(report.total_size_bytes)}.",
        "ok",
    )
    for note in report.notes:
        _say(ctx, note, "warn")


# ----- one copy ---------------------------------------------------------------------------------


def _copy_screen(ctx: CliContext, service: LocalCopyService, copy_id: uuid.UUID) -> None:
    redraw = True
    while True:
        try:
            copy = service.get_copy(copy_id)
        except LocalCopyError:
            return
        if copy.status == "DELETED":
            return
        if redraw:
            begin_screen(ctx, "Local copies", copy.project_path)
            ctx.console.print(render_copies([copy], ctx.clock(), ctx.glyphs))
            _say(ctx, f"Folder: {copy.path}")
        redraw = True
        options = [
            Option("update", "Update", "fetch the base branch and check it out"),
            Option("open", "Open folder", "in your file manager"),
            Option("versions", "Versions", "what each workflow left here"),
            Option("edits", "Discard my edits", "restore files you changed in the copy"),
            Option("delete", "Delete local copy", "the folder and every version in it"),
            Option("back", "Back"),
        ]
        choice = _select(ctx, copy.project_path, options, len(options) - 1)
        if choice is None or choice == "back":
            return
        if choice == "":
            redraw = False
        elif choice == "update":
            _update(ctx, service, copy)
            redraw = False
        elif choice == "open":
            if copy.missing:
                _say(
                    ctx,
                    "The folder is missing; it is cloned again when a workflow needs it.",
                    "warn",
                )
            elif open_folder(copy.path):
                _say(ctx, f"Opened {copy.path}")
            else:
                _say(ctx, f"Could not open a file manager. The folder is {copy.path}")
            redraw = False
        elif choice == "versions":
            _versions_screen(ctx, service, copy_id)
        elif choice == "edits":
            _discard_edits(ctx, service, copy)
            redraw = False
        elif choice == "delete":
            if _delete_copy(ctx, service, copy):
                return
            redraw = False


def _update(ctx: CliContext, service: LocalCopyService, copy: CopyInfo) -> None:
    if copy.busy_by is not None:
        _say(ctx, f"{holder_text(copy.busy_by)}; try again when it is done.", "warn")
        return
    head: list[str] = []
    if _attempt(ctx, lambda: head.append(service.refresh_copy(copy.copy_id))):
        _say(ctx, f"{ctx.glyphs.ok} Updated to {head[0][:7]} on {copy.base_branch}.", "ok")


def _discard_edits(ctx: CliContext, service: LocalCopyService, copy: CopyInfo) -> None:
    if copy.busy_by is not None:
        _say(ctx, f"{holder_text(copy.busy_by)}; try again when it is done.", "warn")
        return
    if not _confirm(
        ctx,
        f"Discard every edit in {display_path(copy.path)}? Edited files go back to the checked-out "
        "commit and files git does not know are removed from that folder.",
    ):
        return
    removed: list[list[str]] = []
    if _attempt(ctx, lambda: removed.append(service.discard_local_edits(copy.copy_id))):
        _say(
            ctx,
            f"{ctx.glyphs.ok} Edits discarded ({len(removed[0])} untracked path(s) removed).",
            "ok",
        )


def _delete_copy(ctx: CliContext, service: LocalCopyService, copy: CopyInfo) -> bool:
    if copy.busy_by is not None:
        _say(ctx, f"{holder_text(copy.busy_by)}; it cannot be deleted now.", "warn")
        return False
    size = format_size(dir_size(copy.path)) if copy.path.exists() else "missing"
    versions = len(service.list_versions(copy.copy_id))
    if not _confirm(
        ctx,
        f"Delete {display_path(copy.path)} ({size}) and the {versions} version(s) in it? "
        f"{NOT_AFFECTED}",
    ):
        return False
    removed: list[int] = []
    if _attempt(
        ctx, lambda: removed.append(service.delete_copy(copy.copy_id, actor=ctx.actor.actor_id))
    ):
        _say(ctx, f"{ctx.glyphs.ok} Deleted {copy.folder} ({removed[0]} version(s) removed).", "ok")
        return True
    return False


# ----- versions ---------------------------------------------------------------------------------


def _versions_screen(ctx: CliContext, service: LocalCopyService, copy_id: uuid.UUID) -> None:
    redraw = True
    while True:
        copy = service.get_copy(copy_id)
        versions = service.list_versions(copy_id)
        if redraw:
            begin_screen(ctx, "Local copies", copy.project_path, "Versions")
            if not versions:
                _say(ctx, "No versions in this copy.")
                wait_back(ctx)
                return
            ctx.console.print(render_versions(versions, ctx.clock(), ctx.glyphs))
        redraw = True
        options = [
            Option(
                f"v:{v.version_id}",
                f"{v.story_id} {v.story_title}".strip()[:60],
                f"{v.status.lower().replace('_', ' ')} · {len(v.iterations)} iteration(s)",
            )
            for v in versions
        ]
        options.append(Option("back", "Back"))
        choice = _select(ctx, "Versions", options, len(options) - 1)
        if choice is None or choice == "back":
            return
        if choice == "":
            redraw = False
        elif choice.startswith("v:"):
            _version_screen(ctx, service, uuid.UUID(choice.removeprefix("v:")))


def _version_screen(ctx: CliContext, service: LocalCopyService, version_id: uuid.UUID) -> None:
    redraw = True
    while True:
        try:
            version = service.get_version(version_id)
            copy = service.get_copy(version.copy_id)
        except LocalCopyError:
            return
        if version.status in ("DELETED", "DISCARDED"):
            return
        if redraw:
            begin_screen(ctx, "Local copies", copy.project_path, "Versions", version.story_id)
            ctx.console.print(render_version_details(version, copy, ctx.glyphs))
        redraw = True
        options = [
            Option("checkout", "Check out this version", "puts its code in the copy's folder"),
        ]
        if app_available(ctx):
            options.append(
                Option("run", "Run this version", "starts its app in the sandbox; opens it here")
            )
        if viewer_available(ctx):
            options += [
                Option(
                    "viewer", "Open the review viewer", "its changes, side by side, in your browser"
                ),
                Option("compare", "Compare with another version", "of this copy, in the viewer"),
            ]
        if version.mr_url:
            options.append(Option("mr", "Open the Draft MR", version.mr_url))
        options += [
            Option("delete", "Delete version", "its local commits and files only"),
            Option("back", "Back"),
        ]
        choice = _select(ctx, version.story_id, options, len(options) - 1)
        if choice is None or choice == "back":
            return
        if choice == "":
            redraw = False
        elif choice == "checkout":
            _checkout(ctx, service, version, copy)
            redraw = False
        elif choice == "run":
            _run_version(ctx, service, version, copy)
            redraw = False
        elif choice == "viewer":
            open_workflow_viewer(ctx, version.workflow_id)
            redraw = False
        elif choice == "compare":
            _compare(ctx, service, version, copy)
            redraw = False
        elif choice == "mr" and version.mr_url:
            if not open_link(version.mr_url):
                _say(ctx, f"Could not open a browser. The Draft MR is {version.mr_url}")
            else:
                _say(ctx, f"Opened {version.mr_url}")
            redraw = False
        elif choice == "delete":
            if _delete_version(ctx, service, version, copy):
                return
            redraw = False


def _compare(
    ctx: CliContext, service: LocalCopyService, version: VersionInfo, copy: CopyInfo
) -> None:
    """Pick the other version of this copy; the viewer shows what changes from this one to it."""
    others = [v for v in service.list_versions(copy.copy_id) if v.version_id != version.version_id]
    if not others:
        _say(ctx, "This copy has no other version to compare with.")
        return
    options = [
        Option(
            f"v:{v.version_id}",
            f"{v.story_id} {v.story_title}".strip()[:60],
            f"{v.status.lower().replace('_', ' ')} · {(v.final_sha or '-')[:7]}",
        )
        for v in others
    ]
    options.append(Option("back", "Back"))
    choice = _select(ctx, f"What changed from {version.story_id} to...", options, len(options) - 1)
    if choice and choice.startswith("v:"):
        open_compare_viewer(ctx, version.version_id, uuid.UUID(choice.removeprefix("v:")))


def _checkout(
    ctx: CliContext, service: LocalCopyService, version: VersionInfo, copy: CopyInfo
) -> None:
    if copy.busy_by is not None:
        _say(ctx, f"{holder_text(copy.busy_by)}; try again when it is done.", "warn")
        return
    head: list[str] = []
    if _attempt(ctx, lambda: head.append(service.checkout_version(version.version_id))):
        _say(
            ctx,
            f"{ctx.glyphs.ok} Checked out {version.story_id} at {head[0][:7]} in "
            f"{display_path(copy.path)}. Open the folder to run it yourself.",
            "ok",
        )


def _run_version(
    ctx: CliContext, service: LocalCopyService, version: VersionInfo, copy: CopyInfo
) -> None:
    """Check the version out, run its app in the sandbox, show the URL, stop on Enter."""
    sessions = app_sessions(ctx)
    if sessions is None:
        _say(ctx, "The running app is not available on this machine (see the line shown earlier).")
        return
    if copy.busy_by is not None:
        _say(ctx, f"{holder_text(copy.busy_by)}; try again when it is done.", "warn")
        return
    if not _attempt(ctx, lambda: service.checkout_version(version.version_id)):
        return
    _say(
        ctx,
        f"Starting the app of {version.story_id} in the sandbox (the first time it installs the "
        "dependencies, which can take minutes)...",
    )
    outcome = sessions.run_blocking(version.workflow_id, copy.path, copy.project_path)
    if isinstance(outcome, str):
        _say(ctx, f"The app could not run: {outcome}", "warn")
        return
    try:
        url = outcome.url or ""
        _say(ctx, f"{ctx.glyphs.ok} Running at {url}", "ok")
        if url and ctx.prompter.interactive:
            ctx.open_url(url)
        wait_back(ctx, "Stop the app")
    finally:
        sessions.release_blocking(version.workflow_id)
        _say(ctx, "The app was stopped.")


def _delete_version(
    ctx: CliContext, service: LocalCopyService, version: VersionInfo, copy: CopyInfo
) -> bool:
    if not _confirm(
        ctx,
        f"Delete the version of {version.story_id} ({len(version.iterations)} iteration(s)) from "
        f"{display_path(copy.path)}? Its local commits and files are removed. {NOT_AFFECTED}",
    ):
        return False
    done = _attempt(
        ctx, lambda: service.delete_version(version.version_id, actor=ctx.actor.actor_id)
    )
    if done:
        _say(ctx, f"{ctx.glyphs.ok} Version deleted.", "ok")
    return done
