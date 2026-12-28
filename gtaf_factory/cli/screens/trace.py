"""The traceability chain of a workflow, from the existing ``TraceabilityService``."""

from __future__ import annotations

import uuid

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.ui.screen import begin_screen, wait_back, workflow_label
from gtaf_factory.cli.ui.tables import render_trace
from gtaf_factory.orchestrator.engineer.resume import resume_budget
from gtaf_factory.orchestrator.traceability.service import TraceabilityService, TraceNotFoundError


def show_trace(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    with ctx.session() as db:
        try:
            report = TraceabilityService(db).get_chain_report(workflow_id)
        except TraceNotFoundError:
            ctx.console.print("That workflow has no stored artefacts.", style="warn")
            return
    problems = [getattr(p, "message", str(p)) for p in report.problems]
    try:
        with ctx.session() as db:
            resumes = resume_budget(db, workflow_id, ctx.policy_factory())
    except Exception:  # noqa: BLE001 - the chain is complete without the resume count
        resumes = None
    ctx.console.print(render_trace(report.chain, ctx.glyphs, problems, resumes))


def trace_screen(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """Dedicated screen showing the full requirement-to-MR traceability chain."""
    begin_screen(ctx, workflow_label(ctx, workflow_id), "Traceability chain")
    show_trace(ctx, workflow_id)
    wait_back(ctx, "Back")
