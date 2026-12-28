"""What happens to a workflow's local version when the workflow ends (LC-50 .. LC-55).

Called from ``WorkflowDriver.finish``, after the summary and after the delivery half released the
local copy. Only a workflow that reached engineering has a version (``pending_decision`` is None
otherwise, and nothing is asked). Two questions follow, each answered by a person:

1. *Save this version* (the default) or *Discard it*. Discarding removes local refs and files only;
   the branch and the Draft MR on GitLab are never touched, and the question says so.
2. *Keep the local copy* (the default) or *Delete it*. Deleting asks again, naming the folder, its
   size and how many saved versions go with it.

Without a terminal (``factory run``) nothing is asked: the version is saved and the copy kept,
unless ``--discard-version`` / ``--delete-local-copy`` say otherwise. A Ctrl+C at a question
leaves the version undecided; it is asked again when the workflow next ends, and can be handled
from the *Local copies* menu. Nothing here can fail a workflow: every problem is one line.
"""

from __future__ import annotations

import uuid

from rich.text import Text

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.local_copy_tracker import display_path
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.orchestrator.local_copies.layout import dir_size, format_size
from gtaf_factory.orchestrator.local_copies.models import VersionInfo
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService

SAVE = "save"
DISCARD = "discard"
KEEP = "keep"
DELETE = "delete"

NOT_AFFECTED = "The branch on GitLab and the Draft MR are not affected."


def _say(ctx: CliContext, text: str, style: str = "muted") -> None:
    ctx.console.print(Text(text, style=style))


def offer_version_decisions(
    ctx: CliContext, workflow_id: uuid.UUID, final_state: str | None = None
) -> None:
    """Ask (or apply the defaults and flags) for this workflow's version. Never raises."""
    factory = ctx.local_copies
    if factory is None:
        return
    try:
        service = factory()
        if not service.enabled:
            return
        version = service.pending_decision(workflow_id)
        if version is None:
            return
        _decide(ctx, service, version, final_state)
    except (KeyboardInterrupt, EOFError):
        _say(
            ctx,
            "Local version left undecided; you are asked again when the workflow ends, or decide "
            "it from the main menu (Local copies).",
        )
    except Exception as exc:  # noqa: BLE001 - fail open: the workflow is finished either way
        _say(ctx, f"Local copy: {type(exc).__name__}: {str(exc)[:200]}", "warn")


def _decide(
    ctx: CliContext, service: LocalCopyService, version: VersionInfo, final_state: str | None
) -> None:
    actor = ctx.actor.actor_id
    save = not ctx.options.discard_version
    if save and ctx.prompter.interactive:
        save = _ask_save(ctx, version)
    info = service.decide_version(
        version.workflow_id, save=save, actor=actor, final_state=final_state
    )
    copy = service.get_copy(info.copy_id)
    where = display_path(copy.path)
    if save:
        _say(
            ctx,
            f"Local version saved: {version.story_id} at {(info.final_sha or '')[:7]} in {where}. "
            "Check it out again from the main menu (Local copies).",
            "ok",
        )
    else:
        _say(ctx, f"Local version discarded. {NOT_AFFECTED}")

    delete = ctx.options.delete_local_copy
    if not delete and ctx.prompter.interactive:
        delete = _ask_delete(ctx, service, copy.copy_id)
    if delete:
        removed = service.delete_copy(copy.copy_id, actor=actor)
        _say(
            ctx,
            f"Local copy deleted: {where} ({removed} saved version(s) removed). {NOT_AFFECTED}",
        )
    else:
        _say(ctx, f"Local copy kept: {where}")


def _ask_save(ctx: CliContext, version: VersionInfo) -> bool:
    options = [
        Option(SAVE, "Save this version", "keep this workflow's code in the local copy"),
        Option(
            DISCARD,
            "Discard it",
            f"removes it from the local copy only. {NOT_AFFECTED}",
        ),
    ]
    iterations = len(version.iterations)
    title = (
        f"Save the local version of {version.story_id} "
        f"({iterations} iteration{'s' if iterations != 1 else ''})?"
    )
    choice = ctx.prompter.select(title, options)
    if choice.startswith("/"):
        raise KeyboardInterrupt  # a command typed instead of an answer: decide later
    return choice == SAVE


def _ask_delete(ctx: CliContext, service: LocalCopyService, copy_id: uuid.UUID) -> bool:
    copy = service.get_copy(copy_id)
    options = [
        Option(KEEP, "Keep the local copy", "so you can open it or run it yourself"),
        Option(DELETE, "Delete it", "removes the folder and every saved version in it"),
    ]
    choice = ctx.prompter.select("Keep or delete the local copy?", options)
    if choice.startswith("/") or choice != DELETE:
        return False
    versions = len(service.list_versions(copy_id))
    size = format_size(dir_size(copy.path)) if copy.path.exists() else "empty"
    return ctx.prompter.confirm(
        f"Delete {display_path(copy.path)} ({size}) and the {versions} version(s) in it? "
        f"{NOT_AFFECTED}"
    )
