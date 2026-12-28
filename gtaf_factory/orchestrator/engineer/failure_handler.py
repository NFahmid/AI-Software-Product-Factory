"""``handle_failure``: the one place a terminal engineering failure is recorded.

An ordered, defensive routine. Each stage runs in its own savepoint and its own ``try``: if the
artefact store, the audit log or the state machine fails halfway, the other stages still run,
the problem is listed in ``result.handler_errors``, and the *original* failure is never replaced
by a recording problem. It never raises and is idempotent (a second call does nothing).

Stages, in order:

1. log the failure (category, step, redacted diagnostics);
2. store the evidence as artefacts: the ``ENGINEERING_RUN`` record marked FAILED (parents: story,
   design, context manifest) and the ``CODE_EXECUTION_RESULT`` with the redacted logs and the
   preserved patch; if the store is unavailable, the evidence goes to a file instead;
3. mark the agent execution FAILED, with the category, the retry count and the tokens and cost of
   every attempt so far;
4. audit the failure and, when no automatic fix will help, an explicit escalation event;
5. write a FAILED checkpoint that carries the failure and the last valid state (the VALID
   checkpoint written when the run began is untouched, so it stays the restart point);
6. move the workflow to ``FAILED`` through the state machine.

Workspace and container cleanup is not done here: ``run_engineering`` does it in ``finally``
blocks, independently, so it happens even if this routine could not do its job.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable
from pathlib import Path

from gtaf_factory.agents.engineer.failures import EngineeringCategory, EngineeringFailure
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.checkpoint import CheckpointStatus
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.checkpoints.exceptions import NoResumableCheckpointError
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.engineer.run_context import ACTOR_ID, RunContext, stamp_checkpoint
from gtaf_factory.orchestrator.engineer.run_records import (
    logs_content,
    run_content,
    safe_content,
    write_run_artefacts,
)
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener

logger = get_logger(__name__)


def handle_failure(ctx: RunContext) -> None:
    """Record ``ctx``'s failure completely and defensively. Never raises."""
    if ctx.failure_recorded:
        return
    ctx.failure_recorded = True
    try:
        _handle(ctx)
    except BaseException as exc:  # noqa: BLE001 - the last line of defence: never mask the failure
        _note(ctx, "handler", exc)


def _handle(ctx: RunContext) -> None:
    info = ctx.info
    if info is None:  # a caller forgot to classify: do it now, with what is known
        info = ctx.classify(ctx.failure or RuntimeError("unknown"), ctx.phase)
        ctx.info = info
    _fill_result(ctx, info)
    _stage(ctx, "log", lambda: _log(ctx, info))
    if ctx.workflow is None:
        return
    if not ctx.started:
        # Pre-flight failure: no state change and no artefacts, but the refusal is audited.
        _stage(ctx, "audit", lambda: _audit_preflight(ctx, info))
        _commit(ctx)
        return

    _stage(ctx, "artefacts", lambda: _store_evidence(ctx))
    _stage(ctx, "execution", lambda: _fail_execution(ctx, info))
    _stage(ctx, "audit", lambda: _audit_failure(ctx, info))
    _stage(ctx, "checkpoint", lambda: _failed_checkpoint(ctx, info))
    _stage(ctx, "state", lambda: _move_to_failed(ctx))
    ctx.result.handler_errors = list(ctx.handler_errors)
    _commit(ctx)
    ctx.result.final_state = ctx.workflow.current_state.value


# ----- stages ---------------------------------------------------------------------------------


def _stage(ctx: RunContext, name: str, action: Callable[[], None]) -> None:
    """Run one stage in a savepoint; a failure is noted, rolled back and does not stop the rest."""
    db = ctx.deps.db
    try:
        with db.begin_nested():
            action()
    except Exception as exc:  # noqa: BLE001 - recorded in handler_errors, never raised
        _note(ctx, name, exc)
        if not db.is_active:  # the transaction itself is unusable: reset it for the next stage
            try:
                db.rollback()
            except Exception as reset_error:  # noqa: BLE001 - nothing more can be done
                logger.warning(
                    "run %s: the session could not be reset after %s: %s",
                    ctx.run_id,
                    name,
                    type(reset_error).__name__,
                )


def _note(ctx: RunContext, stage: str, exc: BaseException) -> None:
    text = f"{stage}: {type(exc).__name__}"
    ctx.handler_errors.append(text)
    ctx.result.handler_errors = list(ctx.handler_errors)
    logger.error("recording the failure of run %s: %s", ctx.run_id, text)


def _commit(ctx: RunContext) -> None:
    try:
        ctx.commit_db()
    except Exception as exc:  # noqa: BLE001 - noted; the session is reset for the caller
        _note(ctx, "commit", exc)
        try:
            ctx.deps.db.rollback()
        except Exception as reset_error:  # noqa: BLE001 - noted, nothing more can be done
            logger.warning(
                "run %s: the session could not be rolled back after a failed commit: %s",
                ctx.run_id,
                type(reset_error).__name__,
            )


def _fill_result(ctx: RunContext, info: EngineeringFailure) -> None:
    r = ctx.result
    r.status = "FAILED"
    r.failure = ctx.clean_obj(info.summary())
    r.retry_count = ctx.retry_log.retries
    r.attempts = [a.as_dict() for a in ctx.retry_log.attempts]
    r.needs_human_intervention = info.needs_human_intervention
    r.recommended_action = info.recommended_action.value
    r.last_valid_state = ctx.last_valid_state or r.initial_state
    r.resume_number = ctx.resume_number
    if ctx.previous_run is not None:
        r.resumed_from_run_artefact_id = str(ctx.previous_run.artefact_id)
    if ctx.spent_any:
        r.total_input_tokens = ctx.spent_input_tokens
        r.total_output_tokens = ctx.spent_output_tokens
        r.total_cost_usd = float(ctx.spent_cost_usd)


def _log(ctx: RunContext, info: EngineeringFailure) -> None:
    # A failure the run classified and recorded is handled: WARNING. ERROR is for what the system
    # could not handle (an unknown category), see factory_common/logging_setup.py.
    handled = info.category is not EngineeringCategory.UNKNOWN
    (logger.warning if handled else logger.error)(
        "engineering run failed run_id=%s workflow_id=%s step=%s category=%s reason=%s "
        "retryable=%s action=%s retries=%d: %s",
        ctx.run_id,
        ctx.wf,
        info.step,
        info.category.value,
        info.reason.value,
        info.retryable,
        info.recommended_action.value,
        ctx.retry_log.retries,
        ctx.clean(info.message),
    )


def _audit_preflight(ctx: RunContext, info: EngineeringFailure) -> None:
    failure = ctx.failure
    ctx.audit(
        AuditEventType.FAILURE,
        "preflight_failed",
        phase=info.step,
        error_category=failure.category if failure else info.category.value,
        failure_category=info.category.value,
        reason=info.reason.value,
        retryable=info.retryable,
        recommended_action=info.recommended_action.value,
        rule_id=failure.rule_id if failure else info.rule_id,
        message=str(failure) if failure else info.message,
    )


def _store_evidence(ctx: RunContext) -> None:
    try:
        run_artefact, logs_artefact = write_run_artefacts(ctx, "FAILED")
    except Exception:  # evidence must survive an unavailable store
        _write_evidence_file(ctx)
        raise
    ctx.result.patch_preserved = bool(ctx.patch)
    ctx.audit(
        AuditEventType.TOOL_INVOCATION,
        "evidence_preserved",
        run_artefact_id=str(run_artefact.artefact_id),
        logs_artefact_id=str(logs_artefact.artefact_id),
        patch_preserved=bool(ctx.patch),
        patch_truncated=ctx.patch_truncated,
        context_manifest_id=ctx.result.context_manifest_id,
        commit_sha=ctx.result.commit_sha,
    )


def _write_evidence_file(ctx: RunContext) -> None:
    """Fallback when the artefact store cannot take the evidence: a private, redacted file."""
    directory = ctx.deps.evidence_dir
    if directory is None:
        return
    try:
        directory.mkdir(parents=True, exist_ok=True)
        content = {
            "run": safe_content(
                ctx, run_content(ctx, "FAILED"), drop=("harness", "failure", "error_traceback")
            ),
            "logs": safe_content(ctx, logs_content(ctx), drop=("patch", "committed_patch")),
        }
        path = Path(directory) / f"{ctx.wf}-{ctx.run_id}.json"
        path.write_text(json.dumps(content, default=str, indent=2), encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        ctx.evidence_files.append(str(path))
        ctx.result.evidence_files = list(ctx.evidence_files)
        logger.warning("run %s: evidence saved to %s", ctx.run_id, path)
    except Exception as exc:  # noqa: BLE001 - noted by the caller's stage handling
        _note(ctx, "evidence_file", exc)


def _fail_execution(ctx: RunContext, info: EngineeringFailure) -> None:
    execution = ctx.execution
    if execution is None:
        return  # failed before the agent started: nothing to blame on the agent
    executions = AgentExecutionService(ctx.deps.db)
    executions.fail(
        execution, f"{info.category.value}.{info.reason.value}: {ctx.clean(info.message)}"
    )
    outputs = [
        a
        for a in (ctx.result.engineering_run_artefact_id, ctx.result.logs_artefact_id)
        if a is not None
    ]
    execution.output_artefact_ids = outputs
    execution.retry_count = ctx.retry_log.retries
    if ctx.spent_any:
        execution.input_tokens = ctx.spent_input_tokens
        execution.output_tokens = ctx.spent_output_tokens
        execution.estimated_cost = ctx.spent_cost_usd if ctx.spent_cost_reported else None
    ctx.deps.db.add(execution)
    ctx.deps.db.flush()


def _audit_failure(ctx: RunContext, info: EngineeringFailure) -> None:
    failure = ctx.failure
    ctx.audit(
        AuditEventType.FAILURE,
        "run_failed",
        phase=info.step,
        error_category=failure.category if failure else info.category.value,
        failure_category=info.category.value,
        reason=info.reason.value,
        retryable=info.retryable,
        recommended_action=info.recommended_action.value,
        needs_human_intervention=info.needs_human_intervention,
        retries=ctx.retry_log.retries,
        retries_exhausted=info.retries_exhausted,
        rule_id=failure.rule_id if failure else info.rule_id,
        message=str(failure) if failure else info.message,
        last_valid_state=ctx.last_valid_state or ctx.result.initial_state,
    )
    if info.needs_human_intervention:
        ctx.audit(
            AuditEventType.FAILURE,
            "escalation_required",
            needs_human_intervention=True,
            recommended_action=info.recommended_action.value,
            reason="retries exhausted" if info.retries_exhausted else info.reason.value,
            category=info.category.value,
            step=info.step,
            resumable_from=ctx.last_valid_state or ctx.result.initial_state,
        )


def _failed_checkpoint(ctx: RunContext, info: EngineeringFailure) -> None:
    """A FAILED checkpoint; the VALID one written when the run began stays the restart point."""
    checkpoints = CheckpointService(ctx.deps.db)
    assert ctx.workflow is not None
    last_valid: str | None
    try:
        last_valid = checkpoints.get_latest_valid(ctx.workflow_id).state.value
    except NoResumableCheckpointError:
        last_valid = ctx.last_valid_state or ctx.result.initial_state
    ctx.last_valid_state = last_valid
    ctx.result.last_valid_state = last_valid
    refs = [a.id for a in (ctx.story, ctx.design) if a is not None]
    if ctx.result.engineering_run_artefact_id:
        run = ArtefactService(ctx.deps.db).get_latest_version(
            uuid.UUID(ctx.result.engineering_run_artefact_id)
        )
        refs.append(run.id)
    failed_checkpoint = checkpoints.create(
        ctx.workflow_id,
        state=ctx.workflow.current_state,
        status=CheckpointStatus.FAILED,
        artefact_refs=refs,
        iteration_count=ctx.workflow.iteration_count,
        error_message=ctx.clean(f"{info.category.value}.{info.reason.value}: {info.message}")[
            :2000
        ],
        orchestrator_context={
            "step": "engineering",
            "run_id": ctx.run_id,
            "iteration": ctx.iteration,
            "failed_step": info.step,
            "category": info.category.value,
            "reason": info.reason.value,
            "retryable": info.retryable,
            "recommended_action": info.recommended_action.value,
            "needs_human_intervention": info.needs_human_intervention,
            "retries": ctx.retry_log.retries,
            "retries_exhausted": info.retries_exhausted,
            "last_valid_state": last_valid,
            "run_artefact_id": ctx.result.engineering_run_artefact_id,
            "logs_artefact_id": ctx.result.logs_artefact_id,
            "context_manifest_id": ctx.result.context_manifest_id,
        },
    )
    stamp_checkpoint(ctx.deps.db, failed_checkpoint)


def _move_to_failed(ctx: RunContext) -> None:
    workflow = ctx.workflow
    assert workflow is not None
    if workflow.current_state is WorkflowState.FAILED:
        return  # idempotent: already there
    machine = WorkflowStateMachine([make_audit_listener(ctx.deps.db, actor_id=ACTOR_ID)])
    machine.transition(ctx.deps.db, workflow, WorkflowState.FAILED)
