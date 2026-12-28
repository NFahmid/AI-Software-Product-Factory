"""Build the escalation report content from what is stored. Deterministic: no model, no I/O beyond
reading the artefact store and the agent execution log.

Every value is copied from a structured field of a stored artefact (an engineering run's recorded
commit and spend, a CI result's status, a review's decision and its blocking issues) or computed
from them (sums). Nothing is summarised by a model and no diff or log is copied. Both review
schema versions are read: a ``review/1``'s string issues get the ids ``V1-<n>``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.schemas.escalation_report import ESCALATION_REPORT_SCHEMA

SUMMARY_CHARS = 200
DESCRIPTION_CHARS = 600
FIX_CHARS = 400


class EscalationReportError(Exception):
    """The report cannot be built: the workflow has no engineering run to report on."""


def build_report_content(
    db: Session,
    workflow: Workflow,
    *,
    reason: str,
    outcome: str,
    base_limit: int,
) -> dict[str, Any]:
    artefacts = ArtefactService(db)
    rows = artefacts.get_for_workflow(workflow.workflow_id)
    runs = _latest_runs(artefacts, rows)
    if not runs:
        raise EscalationReportError("the workflow has no engineering run to report on")

    ci_by_iteration = _latest_by_iteration(a for a in rows if a.type is ArtefactType.CI_RESULT)
    run_iteration = {str(r.artefact_id): int(r.content["iteration"]) for r in runs}
    review_rows = [a for a in rows if a.type is ArtefactType.REVIEW_REPORT]
    review_by_iteration = _latest_by_iteration(
        review_rows, iteration_of=lambda a: _review_iteration(a, run_iteration)
    )

    executions = list(
        db.scalars(select(AgentExecution).where(AgentExecution.workflow_id == workflow.workflow_id))
    )
    entries = []
    for run in runs:
        iteration = int(run.content["iteration"])
        ci = ci_by_iteration.get(iteration)
        review = review_by_iteration.get(iteration)
        tokens = _iteration_spend(run, review, executions)
        entries.append(
            {
                "iteration": iteration,
                "engineering_run_id": str(run.artefact_id),
                "engineering_run_version": run.version,
                "engineering_run_status": str(run.content.get("status") or "UNKNOWN"),
                "commit_sha": run.content.get("commit_sha"),
                "ci_result_id": str(ci.artefact_id) if ci is not None else None,
                "ci_result_version": ci.version if ci is not None else None,
                "ci_outcome": ci.content.get("status") if ci is not None else None,
                "review_id": str(review.artefact_id) if review is not None else None,
                "review_version": review.version if review is not None else None,
                "review_decision": review.content.get("decision") if review is not None else None,
                "blocking_issues": _issue_refs(review),
                **tokens,
            }
        )

    latest_review = (
        max(review_rows, key=lambda a: (a.created_at, a.version)) if review_rows else None
    )
    newest_run = runs[-1]
    allowed = base_limit + int(workflow.granted_iterations or 0)
    return {
        "schema_version": ESCALATION_REPORT_SCHEMA,
        "workflow_id": str(workflow.workflow_id),
        "reason": reason,
        "outcome": outcome,
        "max_engineering_iterations": base_limit,
        "granted_iterations": int(workflow.granted_iterations or 0),
        "allowed_iterations": allowed,
        "iteration_count": int(workflow.iteration_count or 0),
        "current_iteration": int(newest_run.content["iteration"]),
        "branch": newest_run.content.get("branch"),
        "source_story_id": _traced(rows, newest_run, "story_artefact_id", ArtefactType.USER_STORY),
        "source_design_id": _traced(rows, newest_run, "design_artefact_id", ArtefactType.DESIGN),
        "engineering_run_ids": [str(r.artefact_id) for r in runs],
        "review_ids": sorted({str(a.artefact_id) for a in review_rows}),
        "iterations": entries,
        "totals": _totals(executions),
        "unresolved_blocking_issues": _unresolved(latest_review),
    }


# ----- helpers -----------------------------------------------------------------------------


def _latest_runs(artefacts: ArtefactService, rows: list[Artefact]) -> list[Artefact]:
    """The latest version of every engineering run lineage (one per iteration), by iteration."""
    lineages = {a.artefact_id for a in rows if a.type is ArtefactType.ENGINEERING_RUN}
    latest = [artefacts.get_latest_version(lineage) for lineage in lineages]
    return sorted(
        (r for r in latest if isinstance(r.content.get("iteration"), int)),
        key=lambda r: (r.content["iteration"], r.created_at),
    )


def _latest_by_iteration(rows: Any, iteration_of: Any = None) -> dict[int, Artefact]:
    pick = iteration_of or (lambda a: a.content.get("iteration"))
    best: dict[int, Artefact] = {}
    for row in rows:
        iteration = pick(row)
        if not isinstance(iteration, int) or isinstance(iteration, bool):
            continue
        current = best.get(iteration)
        if current is None or (row.created_at, row.version) > (current.created_at, current.version):
            best[iteration] = row
    return best


def _review_iteration(review: Artefact, run_iteration: dict[str, int]) -> int | None:
    """The iteration a review judged: its own field (review/2) or its engineering run's."""
    own = review.content.get("iteration")
    if isinstance(own, int) and not isinstance(own, bool):
        return own
    return run_iteration.get(str(review.content.get("source_engineering_run_id")))


def _issue_refs(review: Artefact | None) -> list[dict[str, str]]:
    if review is None:
        return []
    out = []
    for position, entry in enumerate(review.content.get("blocking_issues") or [], start=1):
        if isinstance(entry, dict):
            ident, text = (
                str(entry.get("id") or f"V1-{position}"),
                str(entry.get("description") or ""),
            )
        else:
            ident, text = f"V1-{position}", str(entry)
        out.append({"id": ident, "summary": _one_line(text, SUMMARY_CHARS)})
    return out[:30]


def _unresolved(review: Artefact | None) -> list[dict[str, Any]]:
    """The latest review's blocking issues, copied from its structured fields only."""
    if review is None:
        return []
    out: list[dict[str, Any]] = []
    for position, entry in enumerate(review.content.get("blocking_issues") or [], start=1):
        if isinstance(entry, dict):
            out.append(
                {
                    "id": str(entry.get("id") or f"V1-{position}"),
                    "category": entry.get("category"),
                    "severity": entry.get("severity"),
                    "location": entry.get("location"),
                    "description": _one_line(
                        str(entry.get("description") or ""), DESCRIPTION_CHARS
                    ),
                    "suggested_fix": _one_line(str(entry["suggested_fix"]), FIX_CHARS)
                    if entry.get("suggested_fix")
                    else None,
                }
            )
        else:
            out.append(
                {
                    "id": f"V1-{position}",
                    "description": _one_line(str(entry), DESCRIPTION_CHARS),
                }
            )
    return out[:30]


def _one_line(text: str, limit: int) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1].rstrip() + "…"


def _traced(
    rows: list[Artefact], run: Artefact, key: str, fallback_type: ArtefactType
) -> str | None:
    trace = run.content.get("traceability")
    named = trace.get(key) if isinstance(trace, dict) else None
    if named:
        return str(named)
    found = [a for a in rows if a.type is fallback_type]
    return str(max(found, key=lambda a: (a.created_at, a.version)).artefact_id) if found else None


def _sum(values: list[int | float | Decimal | None]) -> Any:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _iteration_spend(
    run: Artefact, review: Artefact | None, executions: list[AgentExecution]
) -> dict[str, Any]:
    """Tokens and cost of one iteration: the engineering run's recorded spend (all of its
    attempts) plus the review's execution."""
    raw_spent = run.content.get("spent")
    spent: dict[str, Any] = raw_spent if isinstance(raw_spent, dict) else {}
    review_execution = (
        next((e for e in executions if e.execution_id == review.execution_id), None)
        if review is not None and review.execution_id is not None
        else None
    )
    cost = _sum(
        [
            spent.get("estimated_cost_usd"),
            float(review_execution.estimated_cost)
            if review_execution is not None and review_execution.estimated_cost is not None
            else None,
        ]
    )
    return {
        "input_tokens": _sum(
            [spent.get("input_tokens"), review_execution.input_tokens if review_execution else None]
        ),
        "output_tokens": _sum(
            [
                spent.get("output_tokens"),
                review_execution.output_tokens if review_execution else None,
            ]
        ),
        "estimated_cost_usd": round(float(cost), 6) if cost is not None else None,
    }


def _totals(executions: list[AgentExecution]) -> dict[str, Any]:
    cost = _sum([e.estimated_cost for e in executions])
    return {
        "executions": len(executions),
        "input_tokens": _sum([e.input_tokens for e in executions]),
        "output_tokens": _sum([e.output_tokens for e in executions]),
        "estimated_cost_usd": round(float(cost), 6) if cost is not None else None,
    }
