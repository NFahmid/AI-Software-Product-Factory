"""Start a workflow: problem statement, attachments, interactive run options, and creation.

The statement is validated by ``WorkflowCreateRequest``; errors are shown inline and the text is
kept for editing. Before creating the workflow, the launch menu lets the person start immediately
with Enter or adjust per-run options (live app preview, design gate, push mode, local copy cleanup)
that previously required CLI flags on ``factory run``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError
from rich.table import Table
from rich.text import Text

from gtaf_factory.api.schemas.workflow import WorkflowCreateRequest
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.screens.attachments import (
    ask_attachments,
    describe_for_run,
    describe_in_screen,
    load_attachments,
    print_attachment_error,
    show_attachments,
)
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back
from gtaf_factory.cli.ui.theme import minimal_panel
from gtaf_factory.orchestrator.attachments.describe import record_runs
from gtaf_factory.orchestrator.attachments.intake import AttachmentError, PreparedAttachment
from gtaf_factory.orchestrator.workflows.service import WorkflowService

MAX_FILE_BYTES = 200_000
TITLE_CHARS = 80
PREVIEW_LINES = 10

EDITOR_MESSAGE = (
    "Describe the problem to solve (or give just @path/to/file.md to load it from a file)."
)


class StatementFileError(Exception):
    """The ``@file`` could not be used; the message says why."""


def session_connection(ctx: CliContext) -> uuid.UUID | None:
    """The connection new workflows are bound to: the session target (None = ``.env``)."""
    return ctx.targets.target.connection_id if ctx.targets is not None else None


def read_statement_file(reference: str, base: Path | None = None) -> str:
    """The text of ``@path`` (the leading ``@`` included in ``reference``)."""
    path = Path(reference[1:].strip()).expanduser()
    if not path.is_absolute() and base is not None:
        path = base / path
    try:
        if not path.is_file():
            raise StatementFileError(f"No such file: {path}")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise StatementFileError(f"{path} is larger than {MAX_FILE_BYTES // 1000} kB.")
        return path.read_text(encoding="utf-8").strip()
    except UnicodeDecodeError as exc:
        raise StatementFileError(f"{path} is not UTF-8 text.") from exc
    except OSError as exc:
        raise StatementFileError(f"Cannot read {path}: {exc.strerror or exc}") from exc


def default_title(statement: str) -> str:
    first = next((line.strip() for line in statement.splitlines() if line.strip()), "")
    first = first.lstrip("#").strip()
    return first if len(first) <= TITLE_CHARS else first[: TITLE_CHARS - 3].rstrip() + "..."


def validation_messages(error: ValidationError) -> list[str]:
    out = []
    for item in error.errors():
        where = ".".join(str(p) for p in item.get("loc", ()))
        out.append(f"{where}: {item.get('msg', 'invalid')}")
    return out


def _cleanup_label(ctx: CliContext) -> str:
    if ctx.options.delete_local_copy:
        return "delete local copy on finish"
    if ctx.options.discard_version:
        return "discard local version on finish"
    return "keep saved version"


def _cycle_cleanup(ctx: CliContext) -> None:
    if not ctx.options.discard_version and not ctx.options.delete_local_copy:
        ctx.set_cleanup_policy(discard_version=True, delete_local_copy=False)
    elif ctx.options.discard_version:
        ctx.set_cleanup_policy(discard_version=False, delete_local_copy=True)
    else:
        ctx.set_cleanup_policy(discard_version=False, delete_local_copy=False)


def _confirm_or_adjust_launch(
    ctx: CliContext,
    request: WorkflowCreateRequest,
    attachments: Sequence[PreparedAttachment],
) -> str:
    """Return ``'start'``, ``'edit'``, or ``'cancel'``."""
    lines = request.description.splitlines()
    preview = "\n".join(lines[:PREVIEW_LINES]) + (
        f"\n{ctx.glyphs.ellipsis} ({len(lines) - PREVIEW_LINES} more lines)"
        if len(lines) > PREVIEW_LINES
        else ""
    )
    if not ctx.prompter.interactive:
        ctx.console.print(minimal_panel(Text(preview), title=Text(request.title, style="key")))
        show_attachments(ctx, list(attachments))
        if ctx.targets is not None:
            ctx.console.print(
                f"Repository: {ctx.targets.target.describe()}", style="muted", markup=False
            )
        return (
            "start"
            if ctx.prompter.confirm("Create this workflow and start the PM agent?", default=True)
            else "edit"
        )

    while True:
        begin_screen(ctx, "New workflow", "Review & run options")
        ctx.console.print(
            minimal_panel(
                Text(preview), title=Text(request.title, style="key"), border_style="accent"
            )
        )
        show_attachments(ctx, list(attachments))
        meta = Table.grid(padding=(0, 2))
        meta.add_column(style="muted", no_wrap=True)
        meta.add_column(overflow="fold")
        if ctx.targets is not None:
            meta.add_row("Repository", ctx.targets.target.describe())
        meta.add_row("Push mode", ctx.options.push_mode)
        meta.add_row("Design gate", "ON (pause after Design)" if ctx.design_approval else "off")
        meta.add_row("Live app", "ON" if ctx.options.run_app else "off")
        meta.add_row("Local copy", _cleanup_label(ctx))
        ctx.console.print(meta)

        options = [
            Option(
                "start",
                "Create workflow & start PM agent",
                "press Enter to begin immediately",
                section="LAUNCH",
            ),
            Option(
                "design_gate",
                "Design approval gate",
                "pause after Design agent for your approval",
                section="RUN OPTIONS",
                badge="● ON" if ctx.design_approval else "◌ off",
                badge_style="fg:ansigreen bold" if ctx.design_approval else "fg:ansibrightblack",
            ),
            Option(
                "run_app",
                "Run project app live in sandbox",
                "equivalent to --run-app (needs LOCAL_PREVIEW_APP_ENABLED)",
                section="RUN OPTIONS",
                badge="● ON" if ctx.options.run_app else "◌ off",
                badge_style="fg:ansigreen bold" if ctx.options.run_app else "fg:ansibrightblack",
            ),
            Option(
                "push",
                "Allow live push & Draft MRs",
                "push ai-factory/* branch to GitLab in this session",
                section="RUN OPTIONS",
                badge="● ON" if ctx.options.allow_push else "◌ dry run",
                badge_style="fg:ansigreen bold" if ctx.options.allow_push else "fg:ansiyellow",
            ),
            Option(
                "cleanup",
                f"After finish: {_cleanup_label(ctx)}",
                "cycle keep version / --discard-version / --delete-local-copy",
                section="RUN OPTIONS",
            ),
            Option("edit", "Edit problem statement or attachments", section="LAUNCH"),
            Option("back", "Cancel", section="LAUNCH"),
        ]
        choice = ctx.prompter.select("", options, default=0, allow_space=True)
        if choice == "start":
            return "start"
        if choice == "edit":
            return "edit"
        if choice == "back":
            return "cancel"
        if choice.startswith("/"):
            run_command(ctx, choice)
            continue
        if choice == "design_gate":
            ctx.set_design_approval(not ctx.design_approval)
        elif choice == "run_app":
            ctx.set_run_app(not ctx.options.run_app)
        elif choice == "push":
            if ctx.options.allow_push:
                ctx.disable_push()
            elif not ctx.options.local_fixture:
                if ctx.prompter.confirm(
                    "Allow pushing ai-factory/... branches and opening Draft MRs in this session?"
                ):
                    ctx.enable_push()
        elif choice == "cleanup":
            _cycle_cleanup(ctx)


def new_workflow(ctx: CliContext) -> uuid.UUID | None:
    """Collect and create a workflow; None if the person backed out."""
    begin_screen(ctx, "New workflow")
    statement = ""
    attachments: list[PreparedAttachment] = []
    while True:
        try:
            entered = ctx.prompter.multiline(EDITOR_MESSAGE, initial=statement).strip()
        except KeyboardInterrupt:
            return None
        if entered.startswith("@") and "\n" not in entered:
            try:
                entered = read_statement_file(entered, Path.cwd())
            except StatementFileError as exc:
                ctx.console.print(str(exc), style="err", markup=False)
                statement = ""
                continue
            ctx.console.print(f"Loaded {len(entered):,} characters from the file.", style="muted")
        statement = entered

        try:
            title = ctx.prompter.text("Title", default=default_title(statement), commands=False)
        except KeyboardInterrupt:
            return None
        try:
            request = WorkflowCreateRequest(title=title.strip(), description=statement)
        except ValidationError as exc:
            for message in validation_messages(exc):
                ctx.console.print(f"  {ctx.glyphs.failed} {message}", style="err", markup=False)
            ctx.console.print("Edit and submit again (Ctrl+C to cancel).", style="muted")
            continue

        try:
            attachments = ask_attachments(ctx, attachments)
        except KeyboardInterrupt:
            return None

        try:
            decision = _confirm_or_adjust_launch(ctx, request, attachments)
        except KeyboardInterrupt:
            return None
        if decision == "cancel":
            return None
        if decision == "edit":
            begin_screen(ctx, "New workflow")
            continue

        described = describe_in_screen(ctx, attachments)
        if described is None:
            wait_back(ctx)
            return None

        with ctx.session() as db:
            service = WorkflowService(db)
            workflow = service.create_workflow(
                title=request.title,
                description=request.description,
                source=request.source,
                context=request.context,
                created_by=ctx.actor.actor_id,
                repo_connection_id=session_connection(ctx),
                attachments=described.attachments,
            )
            record_runs(db, workflow.workflow_id, described.runs)
            service.commit()
            workflow_id = workflow.workflow_id
        ctx.console.print(
            f"{ctx.glyphs.ok} Workflow {str(workflow_id)[:8]} created.", style="ok", markup=False
        )
        return workflow_id


def quick_workflow(ctx: CliContext, argument: str, attach: Sequence[str] = ()) -> uuid.UUID | None:
    """``factory run "<problem>"``: create a workflow from the argument (text, or ``@file``) and
    the ``--attach [purpose:]path`` files."""
    statement = argument.strip()
    if statement.startswith("@") and "\n" not in statement:
        try:
            statement = read_statement_file(statement, Path.cwd())
        except StatementFileError as exc:
            ctx.console.print(str(exc), style="err", markup=False)
            return None
    try:
        request = WorkflowCreateRequest(title=default_title(statement), description=statement)
    except ValidationError as exc:
        for message in validation_messages(exc):
            ctx.console.print(f"  {ctx.glyphs.failed} {message}", style="err", markup=False)
        return None
    try:
        attachments = load_attachments(attach)
    except AttachmentError as exc:
        print_attachment_error(ctx, exc)
        return None
    show_attachments(ctx, attachments)
    described = describe_for_run(ctx, attachments)
    if described is None:
        return None
    with ctx.session() as db:
        service = WorkflowService(db)
        workflow = service.create_workflow(
            title=request.title,
            description=request.description,
            source=request.source,
            context=request.context,
            created_by=ctx.actor.actor_id,
            repo_connection_id=session_connection(ctx),
            attachments=described.attachments,
        )
        record_runs(db, workflow.workflow_id, described.runs)
        service.commit()
        workflow_id = workflow.workflow_id
    plural = "" if len(attachments) == 1 else "s"
    files = f" with {len(attachments)} file{plural}" if attachments else ""
    ctx.console.print(
        f"{ctx.glyphs.ok} Workflow {str(workflow_id)[:8]} created{files}: {request.title}",
        style="ok",
        markup=False,
    )
    return workflow_id
