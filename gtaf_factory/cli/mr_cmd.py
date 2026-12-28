"""``factory mr``: what became of the Draft MRs the factory opened, and answering their reviews.

* ``factory mr sync [WORKFLOW]``: read GitLab (read-only) for every workflow whose MR waits for
  people, or one: merged / closed, new review threads, commits people pushed. Prints one line each.
* ``factory mr show WORKFLOW``: the stored picture (threads, pending commits) without any network.
* ``factory mr address WORKFLOW --actor NAME``: start a revision round: the factory answers the open
  review threads on the same branch. Then ``factory`` resumes the workflow.

The factory never resolves a thread, approves or merges.
"""

from __future__ import annotations

import typer
from sqlalchemy.orm import Session

from gtaf_factory.cli.context import default_session
from gtaf_factory.cli.queries import find_workflow
from gtaf_factory.orchestrator.merge_request.lifecycle import (
    MrLifecycleService,
    SyncOutcome,
    SyncResult,
)

mr_app = typer.Typer(
    help="Draft merge requests after the factory opened them.", no_args_is_help=True
)


def lifecycle(db: Session, resolver=None) -> MrLifecycleService:  # type: ignore[no-untyped-def]
    from gtaf_factory.orchestrator.merge_request.gitlab_factory import (
        gitlab_provider,
        workflow_settings,
    )

    return MrLifecycleService(db, gitlab_provider(db, resolver or workflow_settings))


def describe(result: SyncResult) -> str:
    """One plain line for a sync result."""
    mr = f"!{result.mr_iid}" if result.mr_iid else "no MR"
    short = str(result.workflow_id)[:8]
    if result.outcome is SyncOutcome.MERGED:
        return f"{short} {mr}: merged on GitLab; the outcome is recorded."
    if result.outcome is SyncOutcome.CLOSED:
        return f"{short} {mr}: closed without merging; the outcome is recorded."
    if result.outcome is SyncOutcome.ERROR:
        return f"{short} {mr}: could not read GitLab ({result.detail})."
    if result.outcome is SyncOutcome.SKIPPED:
        return f"{short}: skipped ({result.detail})."
    parts = [f"{result.open_threads} open review comment(s)"]
    if result.new_threads:
        parts.append(f"{result.new_threads} new")
    if result.pending_commits:
        parts.append(f"{result.pending_commits} commit(s) pushed by people")
    if result.diverged:
        parts.append("branch rewritten")
    if result.revise_requested_by:
        parts.append(f"revise requested by {result.revise_requested_by}")
    if result.pipeline_status:
        parts.append(f"pipeline {result.pipeline_status}")
    return f"{short} {mr}: " + ", ".join(parts) + "."


@mr_app.command("sync")
def sync(
    workflow: str | None = typer.Argument(None, help="Workflow id or its short prefix."),
) -> None:
    """Read GitLab for the Draft MRs that wait for people (read-only)."""
    with default_session() as db:
        ids = None
        if workflow:
            found = find_workflow(db, workflow)
            if found is None:
                typer.echo(f"No single workflow matches {workflow!r}.", err=True)
                raise typer.Exit(2)
            ids = [found.workflow_id]
        results = lifecycle(db).sync_all(ids)
    if not results:
        typer.echo("No merge request is waiting for review.")
    for result in results:
        typer.echo(describe(result))


@mr_app.command("show")
def show(workflow: str = typer.Argument(..., help="Workflow id or its short prefix.")) -> None:
    """The stored review threads and commit state of a workflow's MR (no network)."""
    with default_session() as db:
        found = find_workflow(db, workflow)
        if found is None:
            typer.echo(f"No single workflow matches {workflow!r}.", err=True)
            raise typer.Exit(2)
        service = MrLifecycleService(db, lambda _wid: None)  # type: ignore[arg-type,return-value]
        state = service.sync_state(found.workflow_id)
        if state is None:
            typer.echo("Not synced yet: run `factory mr sync` first.")
            return
        typer.echo(
            f"MR !{state.mr_iid} ({state.mr_state or 'unknown'}), "
            f"{state.revision_rounds} revision round(s) so far, "
            f"last synced {state.last_synced_at or 'never'}."
        )
        for thread in service.threads(found.workflow_id):
            where = f"{thread.file_path}:{thread.line}" if thread.file_path else "general"
            flag = "resolved" if thread.resolved else thread.status
            typer.echo(f"  [{flag}] {thread.discussion_id[:8]} {where} by {thread.author}")
        for commit in state.pending_adoption or []:
            typer.echo(f"  commit by {commit.get('author')}: {commit.get('title')}")
        if state.diverged:
            typer.echo("  The branch was rewritten: the factory will not build on it.")


@mr_app.command("address")
def address(
    workflow: str = typer.Argument(..., help="Workflow id or its short prefix."),
    actor: str = typer.Option(..., "--actor", help="Who you are; recorded with the request."),
    adopt: bool = typer.Option(
        False, "--adopt-commits", help="Build on the commits people pushed to the branch."
    ),
    thread: list[str] = typer.Option(  # noqa: B008
        [], "--thread", help="Only this discussion id (repeat for more); default: all open."
    ),
) -> None:
    """Ask the factory to answer the open review comments of WORKFLOW's MR."""
    from gtaf_factory.orchestrator.workflows.exceptions import InvalidWorkflowOperationError
    from gtaf_factory.orchestrator.workflows.intervention import InterventionNotAllowedError
    from gtaf_factory.orchestrator.workflows.mr_revision import request_mr_revision

    with default_session() as db:
        found = find_workflow(db, workflow)
        if found is None:
            typer.echo(f"No single workflow matches {workflow!r}.", err=True)
            raise typer.Exit(2)
        workflow_id = found.workflow_id  # read now: the object expires with the commit
        try:
            result = request_mr_revision(
                db,
                workflow_id,
                requested_by=actor,
                trigger="cli",
                thread_ids=thread or None,
                adopt_commits=adopt,
            )
        except (InvalidWorkflowOperationError, InterventionNotAllowedError) as exc:
            typer.echo(f"Not started: {exc}", err=True)
            raise typer.Exit(1) from None
        db.commit()
    typer.echo(
        f"Revision round {result.revision_round} started for {len(result.thread_ids)} comment(s). "
        f"Run `factory` and resume workflow {str(workflow_id)[:8]} to let the factory work."
    )


def register(app: typer.Typer) -> None:
    app.add_typer(mr_app, name="mr")
