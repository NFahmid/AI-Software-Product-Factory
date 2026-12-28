"""Reading what each delivery stage stored (read-only), for the cards the CLI shows.

Every value comes from a stored artefact (the engineering run, the CI result, the review, the Draft
MR); nothing is recomputed. A missing artefact is ``None``: the card then says there is nothing
to show, never a guess.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.failure_report import (
    build_ci_failure_report,
    build_failure_report,
)
from gtaf_factory.cli.stage_failure import build_stage_failure_report, stage_of_state
from gtaf_factory.database.models import (
    AgentExecution,
    AgentExecutionStatus,
    AuditEvent,
    AuditEventType,
    Checkpoint,
    CheckpointStatus,
    Workflow,
    WorkflowState,
)
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService


def _latest_of(
    db: Session, workflow_id: uuid.UUID, kind: ArtefactType, iteration: int | None
) -> dict[str, Any] | None:
    """The newest artefact of ``kind`` for ``iteration`` (the latest iteration if None), as its
    content.

    Newest means last written, not highest version: an iteration can have more than one lineage
    of the same kind (a run recorded as interrupted starts its own, and the resumed run continues
    that one), and two lineages both at version 2 must not be settled by listing order.
    """
    service = ArtefactService(db)
    best: tuple[int, Any, dict[str, Any]] | None = None
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is not kind:
            continue
        latest = service.get_latest_version(ref.artefact_id)
        content = latest.content
        raw = content.get("iteration")
        found = raw if isinstance(raw, int) and not isinstance(raw, bool) else 0
        if iteration is not None and found != iteration:
            continue
        if best is None or (found, latest.created_at) > (best[0], best[1]):
            best = (found, latest.created_at, content)
    return None if best is None else best[2]


def engineering_run(
    db: Session, workflow_id: uuid.UUID, iteration: int | None = None
) -> dict[str, Any] | None:
    return _latest_of(db, workflow_id, ArtefactType.ENGINEERING_RUN, iteration)


def engineering_runs(db: Session, workflow_id: uuid.UUID) -> list[tuple[Any, dict[str, Any]]]:
    """Every engineering run of the workflow, one (newest version) per iteration, oldest first,
    as ``(artefact, content)``."""
    service = ArtefactService(db)
    best: dict[int, tuple[Any, Any]] = {}
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is not ArtefactType.ENGINEERING_RUN:
            continue
        latest = service.get_latest_version(ref.artefact_id)
        raw = latest.content.get("iteration")
        iteration = raw if isinstance(raw, int) and not isinstance(raw, bool) else 0
        if iteration not in best or latest.created_at > best[iteration][0]:
            best[iteration] = (latest.created_at, latest)
    return [(art, art.content) for _, (_, art) in sorted(best.items())]


def stored_patch(db: Session, workflow_id: uuid.UUID, run_id: str | None) -> str:
    """The patch text stored with a run's logs (kept for a failed run), or ``""``."""
    if not run_id:
        return ""
    service = ArtefactService(db)
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is not ArtefactType.CODE_EXECUTION_RESULT:
            continue
        content = service.get_latest_version(ref.artefact_id).content
        patch = content.get("patch")
        if content.get("run_id") == run_id and isinstance(patch, str) and patch.strip():
            return patch
    return ""


def ci_result(
    db: Session, workflow_id: uuid.UUID, iteration: int | None = None
) -> dict[str, Any] | None:
    return _latest_of(db, workflow_id, ArtefactType.CI_RESULT, iteration)


def review_report(
    db: Session, workflow_id: uuid.UUID, iteration: int | None = None
) -> dict[str, Any] | None:
    return _latest_of(db, workflow_id, ArtefactType.REVIEW_REPORT, iteration)


def agent_final_message(db: Session, workflow_id: uuid.UUID, run_id: str | None) -> str | None:
    """What the coding agent said last in the engineering run ``run_id`` (from the stored logs).

    OpenCode's output is stored (already redacted) with the run's logs; its last ``text`` event is
    the agent's own summary, which is often the quickest explanation of a run that changed nothing
    or of a change that is not what the reviewer expected.
    """
    if not run_id:
        return None
    service = ArtefactService(db)
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is not ArtefactType.CODE_EXECUTION_RESULT:
            continue
        content = service.get_latest_version(ref.artefact_id).content
        if content.get("run_id") != run_id:
            continue
        stdout = ((content.get("logs") or {}).get("harness_stdout")) or ""
        last: str | None = None
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "text":
                part = event.get("part")
                text = part.get("text") if isinstance(part, dict) else None
                if isinstance(text, str) and text.strip():
                    last = text.strip()
        return last
    return None


def stored_logs(db: Session, workflow_id: uuid.UUID, run_id: str | None) -> dict[str, Any]:
    """The redacted logs stored with the engineering run ``run_id`` (by step), or ``{}``."""
    if not run_id:
        return {}
    service = ArtefactService(db)
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is not ArtefactType.CODE_EXECUTION_RESULT:
            continue
        content = service.get_latest_version(ref.artefact_id).content
        if content.get("run_id") == run_id and isinstance(content.get("logs"), dict):
            return dict(content["logs"])
    return {}


def _latest_checkpoint(db: Session, workflow_id: uuid.UUID) -> Checkpoint | None:
    """The workflow's newest checkpoint; on a timestamp tie (one transaction) a FAILED one wins."""
    rows = db.scalars(select(Checkpoint).where(Checkpoint.workflow_id == workflow_id)).all()
    if not rows:
        return None
    return max(rows, key=lambda c: (c.created_at, c.status is CheckpointStatus.FAILED))


def _failed_transition(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The metadata of the workflow's last move to FAILED on the audit trail, if any."""
    events = db.scalars(
        select(AuditEvent)
        .where(
            AuditEvent.workflow_id == workflow_id,
            AuditEvent.event_type == AuditEventType.STATE_TRANSITIONED,
        )
        .order_by(AuditEvent.sequence.desc())
    )
    for event in events:
        meta = event.event_metadata or {}
        if str(meta.get("to_state", "")).rsplit(".", 1)[-1] == WorkflowState.FAILED.value:
            return dict(meta)
    return None


def _last_agent_error(db: Session, workflow_id: uuid.UUID) -> str | None:
    execution = db.scalars(
        select(AgentExecution)
        .where(
            AgentExecution.workflow_id == workflow_id,
            AgentExecution.status == AgentExecutionStatus.FAILED,
        )
        .order_by(AgentExecution.started_at.desc())
        .limit(1)
    ).first()
    return execution.error_message if execution is not None else None


def _stage_report(
    db: Session,
    workflow_id: uuid.UUID,
    stage: str,
    *,
    category: str | None,
    message: str | None,
    context: dict[str, Any],
    paused: bool = False,
) -> dict[str, Any]:
    runs = engineering_runs(db, workflow_id)
    run = runs[-1][1] if runs else {}
    iteration = context.get("iteration")
    if not isinstance(iteration, int):
        iteration = run.get("iteration")
    return build_stage_failure_report(
        stage=stage,
        category=category,
        message=message,
        context=context,
        iteration=iteration,
        workflow_id=str(workflow_id),
        ci=ci_result(db, workflow_id, iteration) if runs else None,
        code={"branch": run.get("branch"), "commit": run.get("commit_sha")},
        paused=paused,
    )


#: Stages whose own report already explains a failure fully (the run record, the CI result).
_OWN_REPORT_STAGES = frozenset({"engineering", "ci"})


def failure_report(
    db: Session, workflow_id: uuid.UUID, *, max_resumes: int | None = None
) -> dict[str, Any] | None:
    """The complete report of why the workflow stopped, from the stage that really stopped it.

    The newest checkpoint says where: a FAILED one written by review, the Draft MR step or the
    correction loop gets the stage report (``gtaf_factory.cli.stage_failure``); a failed
    engineering run gets the engineering report; CI checks that blocked the gate get the CI
    report. Optional checks that only warned are never reported as the failure. A workflow in
    FAILED that none of those explain (PM, Design) gets a stage report from the audit trail.

    ``None`` when nothing failed (or nothing ran yet). Built from what was stored, never
    recomputed, so it reads the same right after the failure and weeks later.
    """
    latest = _latest_checkpoint(db, workflow_id)
    failed = latest if latest is not None and latest.status is CheckpointStatus.FAILED else None
    context = dict(failed.orchestrator_context or {}) if failed is not None else {}
    step = context.get("step")
    if failed is not None and step and step not in _OWN_REPORT_STAGES:
        return _stage_report(
            db,
            workflow_id,
            str(step),
            category=context.get("failure_category") or context.get("category"),
            message=failed.error_message,
            context=context,
            paused=failed.state is not WorkflowState.FAILED,
        )

    runs = engineering_runs(db, workflow_id)
    if runs:
        artefact, run = runs[-1]
        if run.get("status") == "FAILED":
            return build_failure_report(
                run,
                logs=stored_logs(db, workflow_id, run.get("run_id")),
                max_resumes=max_resumes,
                workflow_id=str(workflow_id),
                run_artefact_id=str(artefact.artefact_id),
            )
        ci = ci_result(db, workflow_id, run.get("iteration"))
        report = build_ci_failure_report(ci, run=run, workflow_id=str(workflow_id)) if ci else None
        if report is not None:
            return report

    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.current_state is not WorkflowState.FAILED:
        return None
    if failed is not None and step:
        return _stage_report(
            db,
            workflow_id,
            str(step),
            category=context.get("failure_category") or context.get("category"),
            message=failed.error_message,
            context=context,
        )
    moved = _failed_transition(db, workflow_id) or {}
    stage = stage_of_state(moved.get("from_state")) or "unknown"
    return _stage_report(
        db,
        workflow_id,
        stage,
        category=moved.get("failure_category"),
        message=_last_agent_error(db, workflow_id) or (failed.error_message if failed else None),
        context={"last_valid_state": moved.get("from_state")},
    )


def story_criteria(db: Session, workflow_id: uuid.UUID) -> list[str]:
    """The approved story's acceptance criteria, in order (``AC1`` is the first), for the cards
    that show a verdict next to the criterion it is about. Empty when there is no story."""
    service = ArtefactService(db)
    for ref in service.get_for_workflow(workflow_id):
        if ref.type is ArtefactType.USER_STORY:
            content = service.get_latest_version(ref.artefact_id).content
            return [str(c) for c in content.get("acceptance_criteria") or []]
    return []


def merge_request(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    return _latest_of(db, workflow_id, ArtefactType.MERGE_REQUEST, None)


def failing_checks(ci: dict[str, Any]) -> list[tuple[str, str]]:
    """``(check name, the tail of its output)`` for each check that did not pass.

    The output is the redacted excerpt stored with the CI result (head + tail kept), stdout and
    stderr together.
    """
    out: list[tuple[str, str]] = []
    for check in ci.get("checks") or []:
        if check.get("status") in ("passed", "skipped"):
            continue
        parts = []
        for stream in ("stdout", "stderr"):
            text = ((check.get(stream) or {}).get("text") or "").strip()
            if text:
                parts.append(f"--- {stream} ---\n{text}")
        reason = check.get("failure_reason")
        if reason and not parts:
            parts.append(str(reason))
        out.append((str(check.get("name")), "\n".join(parts) or "(no output was captured)"))
    return out


def tail_lines(text: str, count: int = 40) -> str:
    lines = text.splitlines()
    if len(lines) <= count:
        return text
    return "\n".join([f"... ({len(lines) - count} earlier lines not shown)", *lines[-count:]])
