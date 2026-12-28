"""The failure screen: the complete report of why a workflow failed (``/failure <id>``).

Read from what the failed engineering run (or the CI gate) stored, so it is the same report the
run printed when it failed, and it can be opened again later.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.stages import failure_report
from gtaf_factory.cli.ui.failure_card import render_failure_report
from gtaf_factory.cli.ui.screen import begin_screen, wait_back, workflow_label
from gtaf_factory.orchestrator.engineer.resume import resume_budget


def max_resumes(ctx: CliContext, db: Session, workflow_id: uuid.UUID) -> int | None:
    """The resume limit that applies to this workflow (the policy's plus what was granted it), for
    the report's "n of m resumes used" (None if unreadable)."""
    try:
        budget = resume_budget(db, workflow_id, ctx.policy_factory())
        if budget is not None:
            return budget.limit
        return ctx.policy_factory().engineering_retry().max_resumes
    except Exception:  # noqa: BLE001 - the report is still complete without the limit
        return None


def load_report(ctx: CliContext, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    with ctx.session() as db:
        return failure_report(db, workflow_id, max_resumes=max_resumes(ctx, db, workflow_id))


def show_failure(ctx: CliContext, workflow_id: uuid.UUID) -> None:
    """Clear the screen and print the workflow's failure report (or say there is none)."""
    begin_screen(ctx, workflow_label(ctx, workflow_id), "Why it failed")
    report = load_report(ctx, workflow_id)
    if report is None:
        ctx.console.print(
            "Nothing failed in this workflow: its latest engineering run did not fail and its "
            "CI has no failing check.",
            style="muted",
            markup=False,
        )
    else:
        ctx.console.print(render_failure_report(report, ctx.glyphs))
    wait_back(ctx, "Back")


__all__ = ["load_report", "max_resumes", "show_failure"]
