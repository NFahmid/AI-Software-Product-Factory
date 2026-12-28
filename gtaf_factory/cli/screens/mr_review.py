"""The merge request screen of a workflow: what GitLab says, and answering the review comments.

Reached from the workflow hub (``AWAITING_HUMAN_REVIEW`` and after). It reads GitLab (read-only)
when opened, shows the review threads people left, the commits they pushed and a pending
``/factory revise`` note, and lets the person start a revision round. Nothing is resolved,
approved or merged by the factory; the workflow then continues like any other correction.
"""

from __future__ import annotations

import threading
import uuid

from sqlalchemy import select

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.control import OpenWorkflow
from gtaf_factory.cli.mr_cmd import describe, lifecycle
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back, workflow_label
from gtaf_factory.database.models.mr_sync import MrSyncState
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService, SyncResult
from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
from gtaf_factory.orchestrator.workflows.intervention import InterventionNotAllowedError
from gtaf_factory.orchestrator.workflows.mr_revision import request_mr_revision


def _resolver(ctx: CliContext):  # type: ignore[no-untyped-def]
    """Settings of a workflow's repository, from this session's saved connections."""

    def resolve(db, workflow_id):  # type: ignore[no-untyped-def]
        from gtaf_factory.integrations.gitlab.config import GitLabSettings

        if ctx.targets is None:
            return GitLabSettings()
        return ctx.targets.for_workflow(db, workflow_id).gitlab

    return resolve


def sync_workflows(
    ctx: CliContext, workflow_ids: list[uuid.UUID] | None = None
) -> list[SyncResult]:
    """Read GitLab for the waiting MRs (all, or the given workflows); never raises."""
    try:
        with ctx.session() as db:
            return lifecycle(db, _resolver(ctx)).sync_all(workflow_ids)
    except Exception:  # noqa: BLE001 - a sync problem must never break the menu
        return []


def start_background_sync(ctx: CliContext) -> None:
    """Sync every waiting MR in a daemon thread (the home screen never waits for GitLab)."""
    threading.Thread(target=sync_workflows, args=(ctx,), name="mr-sync", daemon=True).start()


def show_mr_home_line(ctx: CliContext) -> None:
    """One home-screen line from what the last sync stored (no network); silent when empty."""
    try:
        with ctx.session() as db:
            rows = db.execute(
                select(MrSyncState, Workflow.current_state)
                .join(Workflow, Workflow.workflow_id == MrSyncState.workflow_id)
                .where(Workflow.current_state == WorkflowState.AWAITING_HUMAN_REVIEW)
            ).all()
            if not rows:
                return
            service = MrLifecycleService(db, lambda _wid: None)  # type: ignore[arg-type,return-value]
            with_comments = sum(1 for s, _ in rows if service.actionable_threads(s.workflow_id))
            comments = sum(len(service.actionable_threads(s.workflow_id)) for s, _ in rows)
            revise = sum(1 for s, _ in rows if s.pending_revise)
    except Exception:  # noqa: BLE001
        return
    if not (with_comments or revise):
        return
    parts = [f"{with_comments} MR(s) have {comments} unanswered review comment(s)"]
    if revise:
        parts.append(f"{revise} asked for a revision on GitLab")
    ctx.console.print(
        "; ".join(parts) + " (Workflows → open one → Merge request review).",
        style="warn",
        markup=False,
    )


def mr_screen(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """Show the MR's review state and offer to answer the comments."""
    while True:
        begin_screen(ctx, workflow_label(ctx, workflow_id), "Merge request review")
        if ctx.plain:
            results = sync_workflows(ctx, [workflow_id])
        else:
            with ctx.console.status("Reading the merge request from GitLab...", spinner="dots"):
                results = sync_workflows(ctx, [workflow_id])
        for result in results:
            ctx.console.print(describe(result), markup=False)
        with ctx.session() as db:
            service = MrLifecycleService(db, lambda _wid: None)  # type: ignore[arg-type,return-value]
            state = service.sync_state(workflow_id)
            threads = [t for t in service.threads(workflow_id)]
            workflow = db.get(Workflow, workflow_id)
            current = workflow.current_state if workflow is not None else None
            pending = list(state.pending_adoption or []) if state is not None else []
            diverged = bool(state and state.diverged)
            rounds = int(state.revision_rounds or 0) if state is not None else 0
            note = state.pending_revise if state is not None else None
        if state is None:
            ctx.console.print(
                "Nothing was read from GitLab yet (no merge request record, or GitLab is "
                "unreachable).",
                style="muted",
                markup=False,
            )
        for thread in threads:
            where = f"{thread.file_path}:{thread.line}" if thread.file_path else "general"
            flag = "resolved" if thread.resolved else thread.status
            first = thread.body.strip().splitlines()[0][:100] if thread.body.strip() else ""
            ctx.console.print(
                f"  [{flag}] {where} ({thread.author}): {first}", markup=False, style="muted"
            )
        for commit in pending:
            ctx.console.print(
                f"  commit by {commit.get('author')}: {commit.get('title')}", markup=False
            )
        if diverged:
            ctx.console.print(
                "  The branch was rewritten (force-push or rebase). The factory will not build "
                "on it; handle the branch in GitLab.",
                style="warn",
                markup=False,
            )
        if note:
            ctx.console.print(
                f"  {note.get('author')} wrote /factory revise on the merge request.", markup=False
            )
        options: list[Option] = []
        can_address = (
            current is WorkflowState.AWAITING_HUMAN_REVIEW
            and not diverged
            and any(t.status == "seen" and not t.resolved for t in threads)
        )
        if can_address:
            options.append(
                Option(
                    "address",
                    "Address the open review comments now",
                    f"round {rounds + 1}: the factory changes the same branch, re-checks and "
                    "replies on each comment",
                )
            )
        options += [Option("refresh", "Read GitLab again"), Option("back", "Back")]
        try:
            choice = ctx.prompter.select("", options, default=0)
        except KeyboardInterrupt:
            return
        if choice == "refresh":
            continue
        if choice == "address":
            if _address(ctx, workflow_id, adopt=bool(pending), pending=len(pending), note=note):
                raise OpenWorkflow(workflow_id)
            wait_back(ctx, "Back")
            continue
        return


def _address(
    ctx: CliContext, workflow_id: uuid.UUID, *, adopt: bool, pending: int, note: dict | None
) -> bool:
    if adopt and not ctx.prompter.confirm(
        f"{pending} commit(s) were pushed to the branch by people. Build on them?",
        default=False,
    ):
        ctx.console.print("Not started: the factory will not build on those commits.", markup=False)
        return False
    try:
        with ctx.session() as db:
            result = request_mr_revision(
                db,
                workflow_id,
                requested_by=ctx.actor.actor_id,
                trigger="mr_note" if note else "cli",
                adopt_commits=adopt,
            )
            db.commit()
    except (InvalidWorkflowOperationError, InterventionNotAllowedError) as exc:
        ctx.console.print(f"Not started: {exc}", style="err", markup=False)
        return False
    ctx.console.print(
        f"Round {result.revision_round}: answering {len(result.thread_ids)} comment(s).",
        style="ok",
        markup=False,
    )
    return True
