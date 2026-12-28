"""CLI presentation and human approval gate for post-workflow evaluation and self-improvement."""

from __future__ import annotations

import uuid
from pathlib import Path

from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from sqlalchemy import select

from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.ui.prompts import Option
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.self_improve_finding import SelfImproveFinding
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.diagnose import (
    DiagnosisOutcome,
    diagnose_failed_evaluation,
    dismiss_finding,
    findings_settled_by,
    mark_findings_decided,
)
from gtaf_factory.orchestrator.self_improve.evaluate import EvaluationOutcome
from gtaf_factory.orchestrator.self_improve.patcher import (
    FactoryPatchError,
    FixNotVerified,
    execute_approved_improvement,
)
from gtaf_factory.orchestrator.self_improve.publisher import FactoryRepoPublisher
from gtaf_factory.orchestrator.self_improve.replay.verify import FixVerification


def render_evaluation_card(ctx: CliContext, outcome: EvaluationOutcome) -> None:
    content = outcome.content
    status_label = "PASSED" if outcome.meets_bar else "NEEDS IMPROVEMENT"
    style = "ok" if outcome.meets_bar else "warn"

    header = Text(
        f"Score: {outcome.score}/100 ({status_label})  |  "
        f"Local repo restored: {'yes' if outcome.restored_cleanly else 'NO'}  |  "
        f"Judge cost: ${outcome.cost_usd:.4f}"
        if outcome.cost_usd is not None
        else f"Score: {outcome.score}/100 ({status_label})  |  "
        f"Local repo restored: {'yes' if outcome.restored_cleanly else 'NO'}",
        style=style,
    )
    requirements = content.get("requirements") or []
    with_blame = any(r.get("stage_blame") for r in requirements)
    table = Table(show_header=True, box=None, pad_edge=False)
    table.add_column("ID", style="key", no_wrap=True)
    table.add_column("Status", no_wrap=True)
    table.add_column("Requirement & Evidence")
    if with_blame:
        table.add_column("Blamed stage", no_wrap=True)
    for req in requirements:
        st = str(req.get("status") or "").upper()
        st_style = "ok" if st == "PASS" else ("warn" if st == "PARTIAL" else "err")
        cells: list[str | Text] = [
            str(req.get("requirement_id")),
            Text(st, style=st_style),
            f"{req.get('requirement')}\n  -> {req.get('evidence')}",
        ]
        if with_blame:
            cells.append(str(req.get("stage_blame") or ""))
        table.add_row(*cells)

    body = Text()
    body.append_text(header)
    live = content.get("live_status")
    if live:
        live_label = {
            "run_live": "the app was run and walked in a browser",
            "not_run_live": "judged from the code and the workflow record only (not run live)",
            "build_failed": "the change FAILED TO BUILD in the demo copy",
            "start_failed": "the app FAILED TO START in the demo copy",
            "walk_failed": "the app ran, but the browser walk could not run",
        }.get(str(live), str(live))
        body.append(f"\nLive check: {live_label}")
    if content.get("workflow_final_state"):
        body.append(f"\nWorkflow ended in: {content['workflow_final_state']}")
    body.append("\n\n" + outcome.summary)
    ctx.console.print(Panel(body, title="Post-Workflow Requirement Evaluation", border_style=style))
    if requirements:
        ctx.console.print(table)
    for finding in content.get("findings") or []:
        loc = f" ({finding['path']}:{finding['line']})" if finding.get("path") else ""
        stage = f" <{finding['stage']}>" if finding.get("stage") else ""
        ctx.console.print(
            f"  [{str(finding.get('severity')).upper()}]{stage}{loc} {finding.get('summary')}: "
            f"{finding.get('details')}",
            style="warn" if finding.get("severity") != "critical" else "err",
            markup=False,
        )
    scores = content.get("stage_scores") or []
    if scores:
        ctx.console.print(
            "  Stage scores (0-10): "
            + ", ".join(f"{s.get('stage')} {s.get('score')}" for s in scores),
            style="muted",
            markup=False,
        )
    if content.get("evidence_dir"):
        shots = len(content.get("screenshots") or [])
        ctx.console.print(
            f"  Evidence ({shots} screenshot(s), logs): {content['evidence_dir']}",
            style="muted",
            markup=False,
        )


def render_proposal_card(ctx: CliContext, diag: DiagnosisOutcome) -> None:
    prop = diag.proposal_content
    files_txt = "\n".join(
        f"  - [{f.get('action')}] {f.get('path')}: {f.get('rationale')}"
        for f in prop.get("target_files") or []
    )
    text = (
        f"Headline:       {prop.get('headline')}\n"
        f"Blamed Stage:   {prop.get('blamed_stage')}  (tier: {prop.get('fix_tier')}, "
        f"severity: {prop.get('severity')})\n"
        f"Pattern Key:    {prop.get('root_cause_category')}\n"
        f"Hybrid Trigger: {diag.trigger.reason}\n\n"
        f"Root Cause:\n{prop.get('root_cause_analysis')}\n\n"
        f"Proposed Factory Fix:\n{prop.get('proposed_fix_spec')}\n\n"
        f"Target Files:\n{files_txt}\n\n"
        f"TDD Plan:\n{prop.get('test_plan')}"
    )
    ctx.console.print(
        Panel(Text(text), title="Proposed Factory Self-Improvement", border_style="key")
    )


def interactive_proposal_gate(
    ctx: CliContext,
    diag: DiagnosisOutcome,
    *,
    workflow_id: uuid.UUID,
    repository_name: str,
    local_repo_path: str = "",
) -> str | None:
    """Prompt the user to approve, refine, queue, or dismiss a factory improvement proposal.

    Returns the created Factory GitLab Draft MR URL when approved and published, else ``None``.
    """
    render_proposal_card(ctx, diag)
    if not ctx.prompter.interactive:
        ctx.console.print(
            "Non-interactive session: proposal saved in database awaiting human approval.",
            style="muted",
            markup=False,
        )
        return None

    with ctx.session() as db:
        also = [
            f"  - {row.blamed_stage}: {row.headline}"
            for row in findings_settled_by(db, diag.proposal_artefact_id)
            if row.finding_id != diag.finding_id
        ]
    if also:
        ctx.console.print(
            "Approving also closes these waiting findings (same stage, used for this proposal):\n"
            + "\n".join(also),
            style="muted",
            markup=False,
        )

    options = [
        Option(
            "approve" if diag.trigger.should_propose_now else "queue",
            "Approve & create Factory Draft MR now"
            if diag.trigger.should_propose_now
            else "Keep queued for batch synthesis (Recommended)",
            "patches factory clone, runs scoped pytest/ruff/mypy, and opens a Draft MR"
            if diag.trigger.should_propose_now
            else diag.trigger.reason,
        ),
        Option(
            "queue" if diag.trigger.should_propose_now else "approve",
            "Queue for batch instead"
            if diag.trigger.should_propose_now
            else "Approve & create Factory Draft MR right now",
            "defer until more runs accumulate"
            if diag.trigger.should_propose_now
            else "override batch threshold and patch the factory immediately",
        ),
        Option("edit", "Add guidance & approve", "attach your own note before patching"),
        Option("dismiss", "Dismiss finding", "no factory change needed"),
    ]
    while True:
        choice = ctx.prompter.select("Self-improvement decision:", options)
        if not choice.startswith("/"):
            break
        run_command(ctx, choice)  # a command decides nothing; its output stays above the menu
    if choice == "dismiss":
        with ctx.session() as db:
            mark_findings_decided(
                db, proposal_artefact_id=diag.proposal_artefact_id, status="DISMISSED"
            )
        ctx.console.print("Proposal dismissed.", style="muted")
        return None
    # Only an explicit approval may change the factory; every other answer keeps the finding.
    if choice not in {"approve", "edit"}:
        ctx.console.print("Finding kept in queue (`self_improve_findings`).", style="muted")
        return None
    extra_note = ""
    if choice == "edit":
        extra_note = ctx.prompter.text("Additional guidance for the factory patch", commands=False)

    ctx.console.print("Generating TDD patch and verifying against factory clone...", style="muted")

    def ask_unverified(verification: FixVerification) -> bool:
        ctx.console.print(verification.markdown(), style="warn", markup=False)
        choice = ctx.prompter.select(
            "The replay did not show that this change helps. Open the merge request anyway?",
            [
                Option("block", "No, do not open it (Recommended)", "the finding stays queued"),
                Option("open", "Open it, labelled unverified", "reviewers see the replay result"),
            ],
        )
        return choice == "open"

    def progress(message: str) -> None:
        ctx.console.print(f"  {message}", style="muted", markup=False)

    try:
        with ctx.session() as db:
            result = execute_approved_improvement(
                db,
                workflow_id=workflow_id,
                proposal_artefact_id=diag.proposal_artefact_id,
                repository_name=repository_name,
                local_repo_path=local_repo_path,
                extra_user_note=extra_note,
                app_config=ctx.settings,
                on_unverified=ask_unverified,
                progress=progress,
            )
    except FixNotVerified as exc:
        ctx.console.print(
            f"{exc}\nNext step: the finding stays queued; add guidance with /improve "
            '("Add guidance & approve") for a different fix.',
            style="warn",
            markup=False,
        )
        return None
    except FactoryPatchError as exc:
        ctx.console.print(
            f"No merge request was opened: {exc}\nNext step: retry from /improve, or add "
            "guidance that narrows the change.",
            style="err",
            markup=False,
        )
        return None
    ctx.console.print(
        f"{ctx.glyphs.ok} Factory Draft MR created: {result.published.mr_url} "
        f"(branch {result.published.source_branch} -> {result.published.target_branch})",
        style="ok",
        markup=False,
    )
    return result.published.mr_url


def show_evaluation_for_workflow(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """``/evaluate <id>``: display stored evaluation report (and proposal if present)."""
    with ctx.session() as db:
        rows = ArtefactService(db).get_for_workflow(workflow_id)
        evals = [a for a in rows if a.type is ArtefactType.EVALUATION_REPORT]
        if not evals:
            ctx.console.print(
                f"Workflow {str(workflow_id)[:8]} has no stored EVALUATION_REPORT yet.",
                style="warn",
                markup=False,
            )
            return
        latest = max(evals, key=lambda a: (a.created_at, a.version))
        c = dict(latest.content)
        outcome = EvaluationOutcome(
            artefact_id=latest.artefact_id,
            content=c,
            score=int(c.get("score") or 0),
            meets_bar=bool(c.get("meets_bar")),
            summary=str(c.get("summary") or ""),
            findings_count=len(c.get("findings") or []),
            critical_count=sum(
                1 for f in (c.get("findings") or []) if f.get("severity") == "critical"
            ),
            restored_cleanly=bool(c.get("restored_cleanly", True)),
            cost_usd=None,
        )
    render_evaluation_card(ctx, outcome)
    ask_for_verdict(ctx, workflow_id, latest.artefact_id)


def ask_for_verdict(ctx: CliContext, workflow_id: uuid.UUID, evaluation_id: uuid.UUID) -> None:
    """Ask once whether the person agrees with this evaluation (calibrates the judge)."""
    from gtaf_factory.orchestrator.self_improve.calibration import (
        agreement,
        record_verdict,
        verdict_for,
    )

    if not ctx.prompter.interactive:
        return
    with ctx.session() as db:
        existing = verdict_for(db, evaluation_id)
    if existing is not None:
        ctx.console.print(f"Your verdict on this evaluation: {existing.verdict}.", style="muted")
        return
    choice = ctx.prompter.select(
        "Do you agree with this evaluation? (it teaches the factory how far to trust its judge)",
        [
            Option("agree", "Agree", "the score and the blamed stages look right"),
            Option("partly", "Partly", "some requirements or the blame are off"),
            Option("disagree", "Disagree", "the judge got it wrong"),
            Option("skip", "Skip for now", "ask again next time"),
        ],
    )
    if choice not in {"agree", "partly", "disagree"}:
        return
    note = ""
    if choice != "agree":
        note = ctx.prompter.text("What did it get wrong? (optional)", commands=False)
    with ctx.session() as db:
        record_verdict(
            db,
            workflow_id=workflow_id,
            evaluation_artefact_id=evaluation_id,
            actor=ctx.actor.actor_id,
            verdict=choice,
            note=note,
        )
        ctx.console.print(f"Saved. {agreement(db).describe().capitalize()}.", style="ok")


def _waiting_findings(ctx: CliContext) -> list[SelfImproveFinding]:
    with ctx.session() as db:
        return list(
            db.scalars(
                select(SelfImproveFinding)
                .where(SelfImproveFinding.status == "QUEUED")
                .order_by(SelfImproveFinding.created_at.desc())
            ).all()
        )


def _dismiss_one_finding(ctx: CliContext, queued: list[SelfImproveFinding]) -> None:
    """Pick one waiting finding, show it, and dismiss it after a yes. Anything else keeps it."""
    options = [
        Option(
            str(row.finding_id),
            f"{str(row.workflow_id)[:8]} {row.blamed_stage} ({row.severity})",
            row.headline,
        )
        for row in queued
    ]
    options.append(Option("back", "Back", "dismiss nothing"))
    picked = ctx.prompter.select("Dismiss which finding?", options, default=len(queued))
    row = next((r for r in queued if str(r.finding_id) == picked), None)
    if row is None:
        return
    analysis = str((row.details or {}).get("root_cause_analysis") or "")
    ctx.console.print(f"{row.headline}\n{analysis}", markup=False)
    if not ctx.prompter.confirm("Dismiss this finding?", default=False):
        return
    with ctx.session() as db:
        done = dismiss_finding(db, row.finding_id)
    ctx.console.print(
        "Finding dismissed." if done else "That finding was no longer waiting.", style="muted"
    )


def show_improve_queue(ctx: CliContext) -> None:
    """``/improve``: inspect waiting findings, dismiss some, or make a proposal from them."""
    from gtaf_factory.orchestrator.self_improve.calibration import agreement

    with ctx.session() as db:
        calibration = agreement(db)
    ctx.console.print(f"Judge calibration: {calibration.describe()}.", style="muted", markup=False)

    while True:
        queued = _waiting_findings(ctx)
        if not queued:
            ctx.console.print("No queued self-improvement findings.", style="ok", markup=False)
            return

        table = Table(title=f"Queued Self-Improvement Findings ({len(queued)})")
        table.add_column("Workflow", style="key", no_wrap=True)
        table.add_column("Stage", no_wrap=True)
        table.add_column("Severity", no_wrap=True)
        table.add_column("Pattern")
        table.add_column("Headline")
        for row in queued:
            table.add_row(
                str(row.workflow_id)[:8],
                row.blamed_stage,
                row.severity,
                row.root_cause_category,
                row.headline,
            )
        ctx.console.print(table)

        if not ctx.prompter.interactive:
            return
        choice = ctx.prompter.select(
            "What next?",
            [
                Option(
                    "propose",
                    "Make one combined proposal",
                    "calls the model; you still approve before anything changes",
                ),
                Option("dismiss", "Dismiss a finding", "for one that needs no factory change"),
                Option("back", "Back", "leave them waiting"),
            ],
            default=2,
        )
        if choice == "dismiss":
            _dismiss_one_finding(ctx, queued)
            continue
        if choice != "propose":
            return
        break

    anchor = queued[0]
    has_open_mr = bool(FactoryRepoPublisher().list_open_self_improve_mrs())
    with ctx.session() as db:
        diag = diagnose_failed_evaluation(
            db,
            workflow_id=anchor.workflow_id,
            repository_name=anchor.repository,
            factory_root=Path.cwd(),
            has_open_factory_mr=has_open_mr,
            app_config=ctx.settings,
        )
    interactive_proposal_gate(
        ctx,
        diag,
        workflow_id=anchor.workflow_id,
        repository_name=anchor.repository,
    )


# ----- the evaluation job queue ----------------------------------------------------------------


def start_evaluation_worker(ctx: CliContext) -> None:
    """Start the background evaluation worker when self-improvement is on (never raises)."""
    try:
        from gtaf_factory.orchestrator.self_improve.worker import start_background_worker

        start_background_worker()
    except Exception:  # noqa: BLE001 - the CLI works without it
        pass


def show_evaluation_queue_line(ctx: CliContext) -> None:
    """One home-screen line when evaluations are waiting or running (silent otherwise)."""
    try:
        from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings
        from gtaf_factory.orchestrator.self_improve.worker import get_dispatcher, pending_jobs

        if not load_self_improve_settings().self_improve_enabled:
            return
        with ctx.session() as db:
            jobs = pending_jobs(db)
    except Exception:  # noqa: BLE001
        return
    if not jobs:
        return
    running = sum(1 for j in jobs if j.status == "RUNNING")
    where = "in the background" if get_dispatcher() is not None else "when the worker starts"
    ctx.console.print(
        f"Evaluations: {len(jobs) - running} waiting, {running} running {where} "
        "(/evaluate jobs to list them).",
        style="muted",
        markup=False,
    )


def show_evaluation_jobs(ctx: CliContext) -> None:
    """``/evaluate jobs``: the latest evaluation jobs and their state."""
    from gtaf_factory.orchestrator.self_improve.worker import recent_jobs

    with ctx.session() as db:
        jobs = recent_jobs(db, limit=20)
        rows = [
            (
                str(j.workflow_id)[:8],
                j.status,
                str((j.payload or {}).get("trigger_state") or ""),
                str(j.attempts),
                j.created_at.strftime("%Y-%m-%d %H:%M") if j.created_at else "",
                (j.error or "").splitlines()[0][:80] if j.error else "",
            )
            for j in jobs
        ]
    if not rows:
        ctx.console.print("No evaluation jobs yet.", style="muted", markup=False)
        return
    table = Table(title="Post-workflow evaluations (latest 20)")
    for name in ("Workflow", "Status", "Trigger", "Tries", "Queued", "Last error"):
        table.add_column(name, no_wrap=name != "Last error")
    for row in rows:
        table.add_row(*row)
    ctx.console.print(table)


def run_evaluation_now(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """``/evaluate run <id>``: queue (if needed) and run one evaluation here, showing progress."""
    from gtaf_factory.database.models.self_improve_job import SelfImproveJob
    from gtaf_factory.orchestrator.self_improve.worker import (
        JobWorker,
        default_handler,
        enqueue_evaluation,
    )

    with ctx.session() as db:
        enqueue_evaluation(db, workflow_id, requested_by="cli")
        job = db.scalar(
            select(SelfImproveJob)
            .where(SelfImproveJob.workflow_id == workflow_id)
            .where(SelfImproveJob.status.in_(("QUEUED", "RUNNING")))
            .order_by(SelfImproveJob.created_at.desc())
        )
        job_id = job.job_id if job is not None else None
        busy = job is not None and job.status == "RUNNING"
    if job_id is None:
        ctx.console.print("Could not queue the evaluation.", style="err", markup=False)
        return
    if busy:
        ctx.console.print(
            "This workflow is being evaluated in the background right now; "
            "see /evaluate jobs, then /evaluate <id> when it is done.",
            style="warn",
            markup=False,
        )
        return

    def progress(message: str) -> None:
        ctx.console.print(f"  {message}", style="muted", markup=False)

    worker = JobWorker(ctx.session, default_handler)
    ctx.console.print(f"Evaluating workflow {str(workflow_id)[:8]}...", style="key", markup=False)
    if not worker.run_job(job_id, progress=progress):
        ctx.console.print(
            "Another process took this evaluation first; see /evaluate jobs.",
            style="warn",
            markup=False,
        )
        return
    with ctx.session() as db:
        done = db.get(SelfImproveJob, job_id)
        status, error = (done.status, done.error) if done is not None else ("?", None)
    if status == "DONE":
        show_evaluation_for_workflow(ctx, workflow_id)
    elif status == "SKIPPED":
        ctx.console.print(f"Nothing to evaluate: {error}", style="warn", markup=False)
    else:
        ctx.console.print(
            f"The evaluation did not finish ({status}): {error}\n"
            "Next step: fix the cause above, then run /evaluate run <id> again.",
            style="err",
            markup=False,
        )
