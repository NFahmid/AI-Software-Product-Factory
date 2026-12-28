"""``factory feedback``, ``factory audit`` and ``factory pipeline``: the learning loop (WS7).

* ``feedback`` records what a person found after the factory delivered a change (a
  ``HUMAN_FEEDBACK`` artefact), so escaped defects are counted by the stage that missed them.
* ``audit`` writes a quality report over recent workflows to ``reports/audit/``.
* ``pipeline`` reads the project's own GitLab pipeline for a workflow's branch, next to the
  factory's sandbox checks. Read-only: it never edits the merge request.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import typer

from gtaf_factory.cli.context import default_session
from gtaf_factory.cli.queries import find_workflow
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.orchestrator.audit.quality_metrics import (
    metrics_since,
    render_summary,
    workflow_metrics,
)
from gtaf_factory.orchestrator.feedback import FeedbackError, record_feedback

_SINCE_RE = re.compile(r"^(\d+)([dhw])$")
_DEFECT_RE = re.compile(r"^(?:(story|design|engineering|tests|review|delivery):)?(.+)$")
REPORT_DIR = Path("reports") / "audit"


def parse_since(text: str) -> timedelta:
    match = _SINCE_RE.match(text.strip().lower())
    if match is None:
        raise typer.BadParameter("use a number and d, h or w, for example 30d")
    n, unit = int(match.group(1)), match.group(2)
    return {"d": timedelta(days=n), "h": timedelta(hours=n), "w": timedelta(weeks=n)}[unit]


def parse_defect(text: str, severity: str = "major") -> dict[str, str]:
    """``"engineering:note lost when the app is killed"`` -> a defect entry."""
    match = _DEFECT_RE.match(text.strip())
    assert match is not None
    return {
        "stage": match.group(1) or "unknown",
        "summary": match.group(2).strip(),
        "severity": severity,
    }


def _workflow_id(db, text: str):  # type: ignore[no-untyped-def]
    workflow = find_workflow(db, text)
    if workflow is None:
        typer.echo(f"No single workflow matches {text!r}.", err=True)
        raise typer.Exit(2)
    return workflow.workflow_id


def feedback(
    workflow: str = typer.Argument(..., help="Workflow id or its short prefix."),
    verdict: str = typer.Option(
        ...,
        "--verdict",
        help="merged | merged_with_fixes | changes_requested | rejected",
    ),
    defect: list[str] = typer.Option(  # noqa: B008
        [],
        "--defect",
        help="A defect found after delivery, optionally prefixed by the stage that should have "
        "caught it: 'tests:the test passes on the old code'. Repeat for more.",
    ),
    severity: str = typer.Option("major", "--severity", help="blocker | major | minor"),
    note: str = typer.Option("", "--note", help="Free text."),
    score: int | None = typer.Option(None, "--score", min=0, max=100),
    actor: str = typer.Option(..., "--actor", help="Who you are; recorded with the feedback."),
) -> None:
    """Record what a person found after the factory delivered WORKFLOW."""
    with default_session() as db:
        wf = _workflow_id(db, workflow)
        try:
            stored = record_feedback(
                db,
                wf,
                actor=actor,
                verdict=verdict,
                defects=[parse_defect(d, severity) for d in defect],
                note=note,
                score=score,
            )
        except FeedbackError as exc:
            typer.echo(f"Feedback not stored: {exc}", err=True)
            raise typer.Exit(1) from None
        db.commit()
        typer.echo(f"Feedback stored as artefact {stored.artefact_id} on workflow {wf}.")


def audit(
    since: str = typer.Option("30d", "--since", help="How far back: 30d, 12h, 4w."),
    workflow: str | None = typer.Option(None, "--workflow", help="Only this workflow."),
    out: Path | None = typer.Option(None, "--out", help="Report file (reports/audit/)."),  # noqa: B008
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of writing a report."),
) -> None:
    """Measure the factory's own output: undeclared changes, weak tests, evidence, escapes."""
    from gtaf_factory.orchestrator.audit.quality_metrics import summarise

    with default_session() as db:
        if workflow:
            summary = summarise([workflow_metrics(db, _workflow_id(db, workflow))])
        else:
            summary = metrics_since(db, datetime.now(UTC) - parse_since(since))
    if as_json:
        data = {k: v for k, v in summary.__dict__.items() if k != "per_workflow"}
        data["per_workflow"] = [q.to_dict() for q in summary.per_workflow]
        typer.echo(json.dumps(data, indent=2, default=str))
        return
    path = out or REPORT_DIR / f"audit-{datetime.now(UTC):%Y%m%d-%H%M%S}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_summary(summary), encoding="utf-8")
    typer.echo(f"{summary.workflows} workflow(s) measured; report written to {path}")


def pipeline(
    workflow: str = typer.Argument(..., help="Workflow id or its short prefix."),
) -> None:
    """Show the project's own GitLab pipeline for WORKFLOW's branch (read-only)."""
    from gtaf_factory.orchestrator.artefacts.service import ArtefactService

    with default_session() as db:
        wf = _workflow_id(db, workflow)
        rows: list[Artefact] = [
            a
            for a in ArtefactService(db).get_for_workflow(wf)
            if a.type is ArtefactType.MERGE_REQUEST
        ]
        if not rows:
            typer.echo("The workflow has no merge request yet.", err=True)
            raise typer.Exit(1)
        mr = max(rows, key=lambda a: (a.created_at, a.version)).content
        branch = str(mr.get("source_branch") or "")
        found = _latest_pipeline(db, wf, branch)
    if found is None:
        typer.echo(f"No pipeline ran for {branch} (merge request !{mr.get('mr_iid')}).")
        return
    typer.echo(f"Pipeline {found.pipeline_id} for {branch}: {found.status}")
    for job in found.jobs:
        typer.echo(f"  - {job.name}: {job.status}")
    sandbox = workflow_metrics_note(mr)
    if sandbox:
        typer.echo(sandbox)


def _latest_pipeline(db, workflow_id, branch: str):  # type: ignore[no-untyped-def]
    """The workflow's repository (its saved connection, or ``.env``), read-only."""
    from gtaf_factory.cli.bootstrap import _session_targets
    from gtaf_factory.database.models.workflow import Workflow
    from gtaf_factory.integrations.gitlab.service import GitLabService
    from gtaf_factory.policy_engine import PolicyEngine

    targets = _session_targets()
    row = db.get(Workflow, workflow_id)
    connection = getattr(row, "repo_connection_id", None)
    gl = targets.resolve(db, targets.target_for_connection(db, connection)).gitlab
    service = GitLabService(gl, policy=PolicyEngine.from_directory(None))
    return service.latest_pipeline_for_branch(str(workflow_id), branch)


def workflow_metrics_note(mr: dict) -> str:  # type: ignore[type-arg]
    status = mr.get("ci_status")
    return f"Factory sandbox checks recorded: {status}" if status else ""


def register(app: typer.Typer) -> None:
    app.command("feedback")(feedback)
    app.command("audit")(audit)
    app.command("pipeline")(pipeline)
