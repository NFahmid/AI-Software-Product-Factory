"""Quality, Audit & Self-Improvement Hub: interactive UI for feedback, audits, pipelines & evals."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from rich.table import Table
from rich.text import Text
from sqlalchemy import func, select

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.quality import REPORT_DIR, parse_since, workflow_metrics_note
from gtaf_factory.cli.screens.workflows import pick_workflow
from gtaf_factory.cli.self_improve_ui import (
    run_evaluation_now,
    show_evaluation_for_workflow,
    show_evaluation_jobs,
    show_improve_queue,
)
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.cli.ui.screen import begin_screen, wait_back, workflow_label
from gtaf_factory.cli.ui.theme import minimal_panel, minimal_table
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.quality_metrics import (
    QualitySummary,
    metrics_since,
    render_summary,
    summarise,
    workflow_metrics,
)
from gtaf_factory.orchestrator.feedback import FeedbackError, record_feedback

VERDICTS: tuple[tuple[str, str, str], ...] = (
    ("merged", "Merged cleanly", "change met expectations without manual fixes"),
    ("merged_with_fixes", "Merged with manual fixes", "merged after human edits on the branch"),
    ("changes_requested", "Changes requested", "needs rework before merging"),
    ("rejected", "Rejected / closed", "change was not suitable to merge"),
)

DEFECT_STAGES: tuple[tuple[str, str], ...] = (
    ("story", "Story (PM missed or misread requirement)"),
    ("design", "Design (architecture or component spec issue)"),
    ("engineering", "Engineering (implementation bug)"),
    ("tests", "Tests (weak or non-discriminating test)"),
    ("review", "Review (reviewer missed defect)"),
    ("delivery", "Delivery / MR packaging"),
)

SEVERITIES: tuple[tuple[str, str], ...] = (
    ("blocker", "Blocker — breaks core flow or build"),
    ("major", "Major — requirement not met or clear bug"),
    ("minor", "Minor — polish, naming or edge case"),
)


def _lookup_pipeline(ctx: CliContext, workflow_id: uuid.UUID, branch: str) -> Any:
    from gtaf_factory.integrations.gitlab.service import GitLabService

    with ctx.session() as db:
        row = db.get(Workflow, workflow_id)
        connection = getattr(row, "repo_connection_id", None)
        if ctx.targets is not None:
            gl = ctx.targets.resolve(db, ctx.targets.target_for_connection(db, connection)).gitlab
        else:
            from gtaf_factory.integrations.gitlab.config import GitLabSettings

            gl = GitLabSettings()
    service = GitLabService(gl, policy=ctx.policy_factory())
    return service.latest_pipeline_for_branch(str(workflow_id), branch)


def pipeline_screen(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """Interactive screen showing the target repository's GitLab CI pipeline for ``workflow_id``."""
    begin_screen(ctx, workflow_label(ctx, workflow_id), "GitLab CI pipeline")
    with ctx.session() as db:
        mrs: list[Artefact] = [
            a
            for a in ArtefactService(db).get_for_workflow(workflow_id)
            if a.type is ArtefactType.MERGE_REQUEST
        ]
        mr = max(mrs, key=lambda a: (a.created_at, a.version)).content if mrs else None
    if mr is None:
        ctx.console.print(
            "This workflow has no Draft merge request yet, so there is no pushed MR branch "
            "pipeline to read.",
            style="muted",
        )
        wait_back(ctx, "Back")
        return

    branch = str(mr.get("source_branch") or "")
    try:
        if ctx.plain:
            found = _lookup_pipeline(ctx, workflow_id, branch)
        else:
            with ctx.console.status(f"Checking GitLab pipeline for {branch}...", spinner="dots"):
                found = _lookup_pipeline(ctx, workflow_id, branch)
    except Exception as exc:  # noqa: BLE001
        ctx.console.print(f"Could not read GitLab pipeline: {exc}", style="err", markup=False)
        wait_back(ctx, "Back")
        return

    if found is None:
        ctx.console.print(
            f"No GitLab pipeline ran for branch {branch} (Draft MR !{mr.get('mr_iid')}).",
            style="muted",
            markup=False,
        )
    else:
        st = str(found.status).lower()
        st_style = "ok" if st == "success" else ("err" if st in {"failed", "canceled"} else "warn")
        ctx.console.print(
            Text.assemble(
                (f"Pipeline #{found.pipeline_id} ", "key"),
                (f"on {branch}: ", "muted"),
                (str(found.status), st_style),
            )
        )
        if found.jobs:
            table = minimal_table(title="Pipeline jobs", expand=False)
            table.add_column("Job")
            table.add_column("Status")
            for job in found.jobs:
                jst = str(job.status).lower()
                j_style = "ok" if jst == "success" else ("err" if jst == "failed" else "muted")
                table.add_row(str(job.name), Text(str(job.status), style=j_style))
            ctx.console.print(table)
    sandbox_note = workflow_metrics_note(mr)
    if sandbox_note:
        ctx.console.print(sandbox_note, style="muted", markup=False)
    wait_back(ctx, "Back")


def feedback_screen(ctx: CliContext, workflow_id: uuid.UUID | None = None) -> None:
    """Guided wizard to record post-delivery human feedback (``HUMAN_FEEDBACK`` artefact)."""
    target_id = workflow_id
    if target_id is None:
        target_id = pick_workflow(ctx, "Record human feedback for workflow", include_terminal=True)
        if target_id is None:
            return

    begin_screen(ctx, workflow_label(ctx, target_id), "Record human feedback")
    with ctx.session() as db:
        deliverables = [
            a
            for a in ArtefactService(db).get_for_workflow(target_id)
            if a.type
            in {
                ArtefactType.MERGE_REQUEST,
                ArtefactType.REVIEW_REPORT,
                ArtefactType.ENGINEERING_RUN,
            }
        ]
    if not deliverables:
        ctx.console.print(
            "This workflow has no engineering run, review or merge request yet, so there is no "
            "delivered change to record feedback against.",
            style="warn",
        )
        wait_back(ctx, "Back")
        return
    if not ctx.prompter.interactive:
        ctx.console.print("Interactive terminal required to fill out feedback form.", style="warn")
        return

    verdict_options = [Option(key, label, desc) for key, label, desc in VERDICTS] + [
        Option("back", "Cancel")
    ]
    try:
        verdict = ctx.prompter.select("How did this workflow's change turn out?", verdict_options)
    except KeyboardInterrupt:
        return
    if verdict not in {k for k, _, _ in VERDICTS}:
        return

    defects: list[dict[str, str]] = []
    while True:
        add_label = (
            f"Add another escaped defect ({len(defects)} added)"
            if defects
            else "Log an escaped defect (optional)"
        )
        step_opts = [
            Option("done", "Continue without adding more defects", "proceed to score & notes"),
            Option("add", add_label, "tag which stage should have caught it"),
            Option("back", "Cancel feedback"),
        ]
        try:
            nxt = ctx.prompter.select("Defects found after delivery", step_opts, default=0)
        except KeyboardInterrupt:
            return
        if nxt == "back":
            return
        if nxt == "done":
            break
        stage_opts = [Option(k, label) for k, label in DEFECT_STAGES]
        sev_opts = [Option(k, label) for k, label in SEVERITIES]
        try:
            stage = ctx.prompter.select("Which stage should have caught it?", stage_opts)
            severity = ctx.prompter.select("Severity", sev_opts, default=1)
            summary = ctx.prompter.text("Short description of the defect", commands=False).strip()
        except KeyboardInterrupt:
            continue
        if summary:
            defects.append({"stage": stage, "severity": severity, "summary": summary})

    score: int | None = None
    try:
        raw_score = ctx.prompter.text(
            "Overall quality score 0–100 (optional; press Enter to skip)", commands=False
        ).strip()
        if raw_score:
            parsed = int(raw_score)
            if 0 <= parsed <= 100:
                score = parsed
            else:
                ctx.console.print("Score outside 0–100 ignored.", style="warn")
        note = ctx.prompter.text("Additional notes (optional)", commands=False).strip()
    except ValueError:
        ctx.console.print("Non-numeric score ignored.", style="warn")
        note = ""
    except KeyboardInterrupt:
        return

    try:
        with ctx.session() as db:
            stored = record_feedback(
                db,
                target_id,
                actor=ctx.actor.actor_id,
                verdict=verdict,
                defects=defects,
                note=note,
                score=score,
            )
            db.commit()
    except FeedbackError as exc:
        ctx.console.print(f"Feedback not stored: {exc}", style="err", markup=False)
        wait_back(ctx, "Back")
        return

    ctx.console.print(
        f"{ctx.glyphs.ok} Feedback saved as artefact {stored.artefact_id} "
        f"(verdict: {verdict}, {len(defects)} defect(s)).",
        style="ok",
        markup=False,
    )
    wait_back(ctx, "Back")


def _render_audit_dashboard(ctx: CliContext, summary: QualitySummary, label: str) -> None:
    share = (
        f"{summary.verified_evidence_share:.0%}"
        if summary.verified_evidence_share is not None
        else "n/a"
    )
    grid = Table.grid(padding=(0, 3))
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(style="key")
    grid.add_column(style="muted", no_wrap=True)
    grid.add_column(style="key")
    grid.add_row(
        "Workflows measured",
        f"{summary.workflows} ({summary.reviewed} reviewed)",
        "Mean iterations",
        str(summary.mean_iterations),
    )
    grid.add_row(
        "Verified 'met' evidence",
        share,
        "Escaped defects",
        f"{summary.escaped_defects} ({summary.with_feedback} with feedback)",
    )
    grid.add_row(
        "Undeclared changes",
        str(summary.undeclared_changes),
        "Weak tests (TD-01)",
        str(summary.non_discriminating_tests),
    )
    grid.add_row(
        "Diff noise files (DH-01)",
        str(summary.diff_noise_files),
        "Unverified story names",
        str(summary.grounding_unknowns),
    )
    if summary.escaped_by_stage:
        by_stage = ", ".join(f"{k}: {v}" for k, v in summary.escaped_by_stage.items())
        grid.add_row("Escapes by stage", by_stage, "", "")

    ctx.console.print(
        minimal_panel(
            grid,
            title=Text(f"Factory Quality Audit ({label})", style="brand"),
            border_style="accent",
        )
    )
    if not summary.per_workflow:
        ctx.console.print("No workflows with engineering runs in this window.", style="muted")
        return

    table = minimal_table(title="Per-workflow quality breakdown", expand=False)
    for col in (
        "Workflow",
        "Iter",
        "Undeclared",
        "TD-01",
        "Met verified",
        "Escaped",
        "Review",
        "Human",
    ):
        table.add_column(
            col, justify="right" if col in {"Iter", "Undeclared", "TD-01", "Escaped"} else "left"
        )
    for q in summary.per_workflow[:25]:
        met = f"{q.met_with_verified_evidence}/{q.met_verdicts}" if q.met_verdicts else "-"
        table.add_row(
            q.workflow_id[:8],
            str(q.iterations),
            str(q.undeclared_changes),
            str(q.non_discriminating_tests),
            met,
            str(q.escaped_defects),
            q.review_decision or "-",
            q.human_verdict or "-",
        )
    ctx.console.print(table)


def audit_screen(ctx: CliContext, *, initial_since: str | None = None) -> None:
    """Interactive Quality Audit dashboard & exporter (``factory audit``)."""
    window = initial_since or "30d"
    single_wf: uuid.UUID | None = None
    while True:
        label = f"workflow {str(single_wf)[:8]}" if single_wf else f"last {window}"
        begin_screen(ctx, "Quality & self-improve", "Quality audit")
        try:
            with ctx.session() as db:
                if single_wf is not None:
                    summary = summarise([workflow_metrics(db, single_wf)])
                else:
                    delta = parse_since(window)
                    summary = metrics_since(db, datetime.now(UTC) - delta)
        except Exception as exc:  # noqa: BLE001
            ctx.console.print(
                f"Invalid window {window!r} ({exc}); falling back to 30d.", style="warn"
            )
            window = "30d"
            continue

        _render_audit_dashboard(ctx, summary, label)
        if not ctx.prompter.interactive:
            return

        options = [
            Option("24h", "Window: last 24 hours", section="TIME WINDOW"),
            Option("7d", "Window: last 7 days", section="TIME WINDOW"),
            Option("30d", "Window: last 30 days", section="TIME WINDOW"),
            Option("single", "Measure a single workflow...", section="TIME WINDOW"),
            Option(
                "save_md", "Export Markdown report", f"writes to {REPORT_DIR}/", section="EXPORT"
            ),
            Option("save_json", "Export JSON report", f"writes to {REPORT_DIR}/", section="EXPORT"),
            Option("back", "Back", section="NAVIGATION"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice.startswith("/"):
            run_command(ctx, choice)
            continue
        if choice in {"24h", "7d", "30d"}:
            single_wf = None
            window = choice
        elif choice == "single":
            picked = pick_workflow(ctx, "Audit single workflow", include_terminal=True)
            if picked is not None:
                single_wf = picked
        elif choice == "save_md":
            path = REPORT_DIR / f"audit-{datetime.now(UTC):%Y%m%d-%H%M%S}.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render_summary(summary), encoding="utf-8")
            ctx.console.print(f"{ctx.glyphs.ok} Report saved to {path}", style="ok", markup=False)
            wait_back(ctx, "Continue")
        elif choice == "save_json":
            path = REPORT_DIR / f"audit-{datetime.now(UTC):%Y%m%d-%H%M%S}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {k: v for k, v in summary.__dict__.items() if k != "per_workflow"}
            data["per_workflow"] = [q.to_dict() for q in summary.per_workflow]
            path.write_text(json.dumps(data, indent=2, default=str) + "\n", encoding="utf-8")
            ctx.console.print(f"{ctx.glyphs.ok} JSON saved to {path}", style="ok", markup=False)
            wait_back(ctx, "Continue")


def improve_screen(ctx: CliContext) -> None:
    begin_screen(ctx, "Quality & self-improve", "Self-improvement queue")
    show_improve_queue(ctx)
    wait_back(ctx, "Back")


def evaluation_jobs_screen(ctx: CliContext) -> None:
    while True:
        begin_screen(ctx, "Quality & self-improve", "Evaluation jobs")
        show_evaluation_jobs(ctx)
        if not ctx.prompter.interactive:
            return
        options = [
            Option("run", "Evaluate a workflow right now", "pick a workflow and run the judge"),
            Option(
                "view", "View stored evaluation report", "open report & record calibration verdict"
            ),
            Option("back", "Back"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=2)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice == "run":
            wf_id = pick_workflow(ctx, "Evaluate workflow now", include_terminal=True)
            if wf_id is not None:
                begin_screen(ctx, workflow_label(ctx, wf_id), "Running evaluation")
                run_evaluation_now(ctx, wf_id)
                wait_back(ctx, "Back")
        elif choice == "view":
            wf_id = pick_workflow(ctx, "View evaluation report", include_terminal=True)
            if wf_id is not None:
                begin_screen(ctx, workflow_label(ctx, wf_id), "Evaluation report")
                show_evaluation_for_workflow(ctx, wf_id)
                wait_back(ctx, "Back")


def quality_hub_screen(ctx: CliContext) -> None:
    """Unified Quality, Audit & Self-Improvement Hub."""
    while True:
        begin_screen(ctx, "Quality & self-improve")
        queued_count = 0
        try:
            from gtaf_factory.orchestrator.self_improve.calibration import agreement

            with ctx.session() as db:
                queued_count = int(
                    db.scalar(
                        select(func.count())
                        .select_from(SelfImproveFinding)
                        .where(SelfImproveFinding.status == "QUEUED")
                    )
                    or 0
                )
                cal = agreement(db).describe()
            ctx.console.print(
                Text(
                    f"Queued findings: {queued_count}  {ctx.glyphs.dot}  Judge calibration: {cal}",
                    style="muted",
                )
            )
        except Exception:  # noqa: BLE001
            pass

        if not ctx.prompter.interactive:
            wait_back(ctx)
            return

        options = [
            Option(
                "improve",
                "Self-improvement findings & proposals",
                "inspect queued findings, dismiss or synthesize a Factory Draft MR",
                section="SELF-IMPROVEMENT",
                badge=f"● {queued_count} queued" if queued_count else "",
                badge_style="fg:ansiyellow bold",
            ),
            Option(
                "jobs",
                "Post-workflow evaluations",
                "view evaluation job queue, inspect reports or run evaluation now",
                section="SELF-IMPROVEMENT",
            ),
            Option(
                "audit",
                "Quality audit dashboard",
                "measure undeclared changes, weak tests, verified evidence & escapes",
                section="QUALITY & LEARNING LOOP",
            ),
            Option(
                "feedback",
                "Record human review feedback",
                "log merge verdict, score and escaped defects on a workflow",
                section="QUALITY & LEARNING LOOP",
            ),
            Option(
                "pipeline",
                "Check project GitLab CI pipeline",
                "inspect target repository pipeline jobs for a workflow's branch",
                section="QUALITY & LEARNING LOOP",
            ),
            Option("back", "Back to the main menu", section="NAVIGATION"),
        ]
        try:
            choice = ctx.prompter.select("", options, default=len(options) - 1)
        except KeyboardInterrupt:
            return
        if choice == "back":
            return
        if choice.startswith("/"):
            run_command(ctx, choice)
            continue
        if choice == "improve":
            improve_screen(ctx)
        elif choice == "jobs":
            evaluation_jobs_screen(ctx)
        elif choice == "audit":
            audit_screen(ctx)
        elif choice == "feedback":
            feedback_screen(ctx)
        elif choice == "pipeline":
            wf_id = pick_workflow(ctx, "Check GitLab pipeline for workflow", include_terminal=True)
            if wf_id is not None:
                pipeline_screen(ctx, wf_id)
