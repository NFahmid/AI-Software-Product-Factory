"""The files of a new request: ``--attach [purpose:]path``, the questions of the intake screen,
and showing the written description of each image before any agent works from it.

Checking and describing the files is ``orchestrator.attachments``; this is only what the person
types and sees. With ``factory pc`` the paths are on the PC, where the CLI runs.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from gtaf_factory.agents.attachment_describe.agent import AttachmentDescribeAgent
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.format import usd
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.text_safety import display_safe
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.orchestrator.attachments.describe import (
    AttachmentDescriber,
    DescriptionRun,
    clean_notes,
)
from gtaf_factory.orchestrator.attachments.intake import (
    ACCEPTED,
    AttachmentError,
    AttachmentLimits,
    PreparedAttachment,
    check_set,
    load_attachment,
)

ATTACHMENT_NOTICE = (
    "Files go to the model provider (images first, to be described for you to check) and images "
    "cannot be checked for secrets, so attach nothing private. The story, design, code and review "
    "use them, and previewed screens are compared with your mockups (advice only)."
)
CLEAR_WORD = "clear"
PURPOSES = (
    Option(AttachmentPurpose.REFERENCE.value, "Reference", "anything that helps explain"),
    Option(AttachmentPurpose.MOCKUP.value, "Mockup", "how it should look"),
    Option(AttachmentPurpose.BUG.value, "Bug", "what is wrong now"),
)
ACCEPT, EDIT, RETRY, WITHOUT, CANCEL = "accept", "edit", "retry", "without", "cancel"
REVIEW = (
    Option(ACCEPT, "Accept", "the agents will rely on this text"),
    Option(EDIT, "Edit", "correct it first"),
    Option(CANCEL, "Cancel", "create nothing"),
)
FAILED = (
    Option(RETRY, "Try again"),
    Option(WITHOUT, "Continue without a description", "the image is still attached"),
    Option(CANCEL, "Cancel", "create nothing"),
)


@dataclass
class Described:
    """The files with their descriptions, and the model runs that made them (to be recorded)."""

    attachments: list[PreparedAttachment]
    runs: list[DescriptionRun] = field(default_factory=list)


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def parse_attachment_spec(spec: str) -> tuple[AttachmentPurpose | None, Path]:
    """``[purpose:]path`` as typed, dragged into a terminal (quotes, escaped spaces) or passed on
    the command line. The purpose is None when none was named; raises ``AttachmentError``."""
    text = _unquote(spec)
    purpose: AttachmentPurpose | None = None
    head, colon, tail = text.partition(":")
    if colon and head.strip().lower() in {p.value for p in AttachmentPurpose}:
        purpose = AttachmentPurpose(head.strip().lower())
        text = _unquote(tail)
    if not text:
        raise AttachmentError("Give the path of a file.")
    path = Path(text)
    if os.sep == "/" and "\\ " in text and not path.expanduser().exists():
        path = Path(text.replace("\\ ", " "))
    return purpose, path


def load_attachments(specs: Sequence[str]) -> list[PreparedAttachment]:
    """The checked files of ``--attach``, in order; raises ``AttachmentError``."""
    limits = AttachmentLimits.from_settings()
    loaded = []
    for spec in specs:
        purpose, path = parse_attachment_spec(spec)
        loaded.append(load_attachment(path, purpose or AttachmentPurpose.REFERENCE, limits))
    return check_set(loaded, limits)


def print_attachment_error(ctx: CliContext, error: AttachmentError) -> None:
    ctx.console.print(f"{ctx.glyphs.failed} {display_safe(str(error))}", style="err", markup=False)


def _say_masked(ctx: CliContext, attachment: PreparedAttachment) -> None:
    if attachment.masked:
        ctx.console.print(
            f"Text that looks like a secret was masked in {attachment.filename}.",
            style="warn",
            markup=False,
        )


def show_attachments(ctx: CliContext, attachments: Sequence[PreparedAttachment]) -> None:
    """What will go with the workflow, and what to know about it. Nothing for no files."""
    if not attachments:
        return
    table = Table.grid(padding=(0, 2))
    for attachment in attachments:
        table.add_row(
            Text(attachment.filename, style="key"),
            Text(attachment.purpose.value),
            Text(f"{attachment.size_bytes:,} bytes", style="muted"),
        )
    ctx.console.print(Text("Attached files:"))
    ctx.console.print(table)
    for attachment in attachments:
        _say_masked(ctx, attachment)
    ctx.console.print(ATTACHMENT_NOTICE, style="warn", markup=False)


def ask_attachments(
    ctx: CliContext, current: Sequence[PreparedAttachment] = ()
) -> list[PreparedAttachment]:
    """Ask for files one at a time until an empty answer (or the file limit).

    ``current`` are the files already chosen, kept unless the person clears them. Ctrl+C is raised.
    """
    limits = AttachmentLimits.from_settings()
    chosen = list(current)
    if chosen:
        names = ", ".join(a.filename for a in chosen)
        ctx.console.print(f"Already attached: {names}", style="muted", markup=False)
    else:
        ctx.console.print(f"You can attach files: {ACCEPTED}.", style="muted", markup=False)
    while len(chosen) < limits.max_files:
        question = "Attach a file (path, or empty to continue"
        question += f"; '{CLEAR_WORD}' removes all)" if chosen else ")"
        answer = ctx.prompter.text(question, commands=False).strip()
        if not answer:
            break
        if answer.lower() == CLEAR_WORD:
            chosen = []
            ctx.console.print("Removed all attached files.", style="muted", markup=False)
            continue
        try:
            purpose, path = parse_attachment_spec(answer)
            # Read before asking what it is for: a bad path is said at once.
            loaded = load_attachment(path, purpose or AttachmentPurpose.REFERENCE, limits)
            check_set([*chosen, loaded], limits)
        except AttachmentError as exc:
            print_attachment_error(ctx, exc)
            continue
        if purpose is None:
            what = _choose(ctx, f"What is {loaded.filename}?", PURPOSES)
            loaded = replace(loaded, purpose=AttachmentPurpose(what))
        chosen = check_set([*chosen, loaded], limits)
        ctx.console.print(
            f"{ctx.glyphs.ok} Attached {chosen[-1].filename} ({chosen[-1].purpose.value})",
            style="ok",
            markup=False,
        )
    return chosen


def _choose(ctx: CliContext, title: str, options: Sequence[Option]) -> str:
    """The key of the chosen option. A ``/command`` typed instead runs and decides nothing."""
    keys = {option.key for option in options}
    while True:
        choice = ctx.prompter.select(title, options, footer=False)
        if choice in keys:
            return choice
        from gtaf_factory.cli.commands import run_command  # imports the screens, so not on top

        run_command(ctx, choice)


# -- the descriptions of the images ----------------------------------------------------------


def _describer(ctx: CliContext) -> AttachmentDescriber:
    """The vision model of this session's repository (a saved connection may carry its own key)."""
    if ctx.vision_llm_for is None:
        raise AttachmentError("This session has no model that can read images.")
    app = ctx.settings
    if ctx.targets is not None:
        with ctx.session() as db:
            app = ctx.targets.resolve(db, ctx.targets.target).app
    agent = AttachmentDescribeAgent(
        ctx.vision_llm_for(app), temperature=app.visual_review_temperature
    )
    return AttachmentDescriber(
        agent, model=app.visual_review_model, max_chars=app.attachment_max_notes_chars
    )


def _try(
    ctx: CliContext, attachment: PreparedAttachment, described: Described
) -> tuple[DescriptionRun | None, str]:
    """One attempt: the run (None when no model could be set up) and what went wrong."""
    try:
        describer = _describer(ctx)
    except Exception as exc:  # noqa: BLE001 - said to the person, who decides
        return None, str(exc)
    ctx.console.print(
        f"Describing {attachment.filename} with {describer.model}...",
        style="muted",
        markup=False,
    )
    run = describer.describe(attachment)
    described.runs.append(run)
    return run, run.error or ""


def _show(ctx: CliContext, attachment: PreparedAttachment, run: DescriptionRun) -> None:
    ctx.console.print(
        Panel(
            Text(display_safe(run.text or "")),
            title=Text(f"{attachment.filename} ({attachment.purpose.value})", style="key"),
            title_align="left",
        )
    )
    ctx.console.print(f"Description cost: {usd(run.cost_usd)}", style="muted", markup=False)


def _failure(ctx: CliContext, attachment: PreparedAttachment, reason: str) -> None:
    ctx.console.print(
        f"{ctx.glyphs.failed} Could not describe {attachment.filename}: {display_safe(reason)}",
        style="err",
        markup=False,
    )


def _nothing_created(ctx: CliContext, described: Described) -> None:
    costs = [run.cost_usd for run in described.runs if run.cost_usd is not None]
    spent = (
        f" Describing cost {usd(sum(costs, Decimal(0)))}, which is not in the cost report."
        if costs
        else ""
    )
    ctx.console.print(f"Nothing was created.{spent}", style="warn", markup=False)


def _with_notes(
    attachment: PreparedAttachment, run: DescriptionRun, notes: str
) -> PreparedAttachment:
    return replace(attachment, notes=notes, notes_model=run.model, notes_edited=notes != run.text)


def _edit(ctx: CliContext, attachment: PreparedAttachment, run: DescriptionRun) -> str:
    """The person's version of the description; an empty answer leaves it as it was."""
    limit = ctx.settings.attachment_max_notes_chars
    text = run.text or ""
    while True:
        text = ctx.prompter.multiline(
            f"Edit the description of {attachment.filename}", initial=text
        )
        cleaned = clean_notes(text)
        if len(cleaned) <= limit:
            return cleaned or run.text or ""
        ctx.console.print(
            f"That is {len(cleaned):,} characters; the limit is {limit:,}.",
            style="err",
            markup=False,
        )


def describe_for_run(
    ctx: CliContext, attachments: Sequence[PreparedAttachment]
) -> Described | None:
    """``factory run``: describe each image and show it. None (nothing to create) when one fails."""
    described = Described(list(attachments))
    for index, attachment in enumerate(described.attachments):
        if attachment.kind is not AttachmentKind.IMAGE:
            continue
        run, reason = _try(ctx, attachment, described)
        if run is None or run.text is None:
            _failure(ctx, attachment, reason)
            _nothing_created(ctx, described)
            return None
        _show(ctx, attachment, run)
        described.attachments[index] = _with_notes(attachment, run, run.text)
    return described


def describe_in_screen(
    ctx: CliContext, attachments: Sequence[PreparedAttachment]
) -> Described | None:
    """The intake screen: describe each image; the person accepts, corrects, retries or gives up.
    None (nothing to create) when they give up, with Ctrl+C too."""
    described = Described(list(attachments))
    try:
        for index, attachment in enumerate(described.attachments):
            if attachment.kind is not AttachmentKind.IMAGE:
                continue
            while True:
                run, reason = _try(ctx, attachment, described)
                if run is not None and run.text is not None:
                    _show(ctx, attachment, run)
                    choice = _choose(ctx, "Is this description right?", REVIEW)
                    if choice == CANCEL:
                        _nothing_created(ctx, described)
                        return None
                    notes = run.text if choice == ACCEPT else _edit(ctx, attachment, run)
                    described.attachments[index] = _with_notes(attachment, run, notes)
                    break
                _failure(ctx, attachment, reason)
                choice = _choose(ctx, "What now?", FAILED)
                if choice == CANCEL:
                    _nothing_created(ctx, described)
                    return None
                if choice == WITHOUT:
                    break
    except KeyboardInterrupt:
        _nothing_created(ctx, described)
        return None
    return described


__all__ = [
    "ATTACHMENT_NOTICE",
    "Described",
    "ask_attachments",
    "describe_for_run",
    "describe_in_screen",
    "load_attachments",
    "parse_attachment_spec",
    "print_attachment_error",
    "show_attachments",
]
