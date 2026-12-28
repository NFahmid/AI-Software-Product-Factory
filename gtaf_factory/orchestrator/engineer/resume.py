"""Resume the engineering step after a failure (the engineering step only; resuming other stages is handled by ``orchestrator.stage_resume``).

``prepare_resume`` decides whether a workflow may be resumed and, if so, returns it to the state
it had when the engineering run began (the latest VALID checkpoint written by ``run_engineering``);
``resume_engineering`` then runs the step again with a fresh workspace.

What a resume does *not* do: it never reuses the failed attempt's workspace, never calls the PM or
Design agents, never regenerates the story, the design or the context manifest (the assembler
finds the manifest for identical inputs and reuses it), and never touches the failed run's
artefact: the new run is stored as its next version.

When it refuses: the workflow is not ``FAILED`` (or a presumed-dead ``ENGINEERING_RUNNING``);
there is no preserved last valid state; the failure needs a human (``HUMAN_INTERVENTION`` or
``ABORT``) and no explicit, attributed override was given; the iteration was already resumed as
often as it may be. The retry budget is shared: a run only gets what the earlier runs of the
iteration left of the global cap.

How often it may be resumed is the policy's ``max_resumes`` plus what a person granted this one
workflow (``grant_resumes``: who and why are recorded on the audit trail), never more than the
hard cap in code. ``check_resumable`` asks all of this without changing anything, so a caller can
refuse before it does any work; every refusal carries plain-language next steps (``hints``).

A run that crashed (process killed) leaves the workflow in ``ENGINEERING_RUNNING`` with no result.
``detect_stale_run`` recognises that (no run artefact for the run id recorded at its start, and
older than ``stale_after_seconds``); the resume then records the run as interrupted and fails the
workflow through the state machine before restoring it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.failures import (
    EngineeringCategory,
    EngineeringFailure,
    FailureReason,
    RecommendedAction,
)
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.engineer.run import run_engineering
from gtaf_factory.orchestrator.engineer.run_context import (
    ACTOR_ID,
    RUN_ARTEFACT_SCHEMA,
    EngineeringDeps,
    stamp_checkpoint,
)
from gtaf_factory.orchestrator.engineer.run_models import (
    EngineeringRunOptions,
    EngineeringRunResult,
)
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine.invariants import MAX_ENGINEERING_RESUMES

logger = get_logger(__name__)

RESUME_ACTOR = "engineering_resume"
NEEDS_OVERRIDE = frozenset({RecommendedAction.HUMAN_INTERVENTION, RecommendedAction.ABORT})
#: The audit event (``HUMAN_APPROVAL`` with this ``event`` name) that raises one workflow's limit.
GRANT_EVENT = "resume_limit_raised"
#: How many resumes one grant adds when a person does not choose.
DEFAULT_GRANT = 3


@dataclass(frozen=True, slots=True)
class ResumeBudget:
    """How often a workflow's failed engineering run may still be resumed, and why it failed.

    ``limit`` is what applies now: the policy's ``max_resumes`` plus what people granted this
    workflow, never above ``hard_cap``. ``resumed`` counts the resumes already made.
    """

    iteration: int
    resumed: int
    policy_limit: int
    granted: int
    hard_cap: int
    last_failure: str | None = None  # "CATEGORY.REASON"
    failed_step: str | None = None
    failure_message: str | None = None

    @property
    def limit(self) -> int:
        return min(self.policy_limit + self.granted, self.hard_cap)

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.resumed)

    @property
    def exhausted(self) -> bool:
        return self.resumed >= self.limit

    @property
    def raisable_by(self) -> int:
        """How many more resumes a grant could add before the hard cap."""
        return max(0, self.hard_cap - self.limit)


class ResumeRefusedError(Exception):
    """The engineering step may not be resumed; ``code`` says why (stable, for callers).

    ``hints`` are plain-language next steps; ``budget`` is set when the refusal is about the
    number of resumes (or the failure behind it), so a caller can show it or offer a grant.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        hints: tuple[str, ...] = (),
        budget: ResumeBudget | None = None,
    ) -> None:
        self.code = code
        self.hints = hints
        self.budget = budget
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ResumeOverride:
    """A human's explicit decision to resume a failure that needs human intervention."""

    by: str
    reason: str

    def __post_init__(self) -> None:
        if not self.by.strip() or not self.reason.strip():
            raise ValueError("a resume override needs who (by) and why (reason)")


@dataclass(frozen=True, slots=True)
class ResumePlan:
    workflow_id: uuid.UUID
    iteration: int
    restored_state: WorkflowState
    previous_run_artefact_id: str | None
    resume_number: int
    override: ResumeOverride | None
    was_stale: bool


@dataclass(frozen=True, slots=True)
class StaleRun:
    run_id: str
    checkpoint: Checkpoint
    iteration: int
    # The run's own FAILED record exists (only the state change to FAILED was lost): the run
    # is certainly over, so no waiting and nothing more to record.
    failure_recorded: bool = False


# ----- queries --------------------------------------------------------------------------------


def _engineering_checkpoints(db: Session, workflow_id: uuid.UUID) -> list[Checkpoint]:
    rows = CheckpointService(db).list_for_workflow(workflow_id)
    return [c for c in rows if (c.orchestrator_context or {}).get("step") == "engineering"]


def has_engineering_run(db: Session, workflow_id: uuid.UUID) -> bool:
    """Did an engineering run ever start for this workflow (does it have a restart point)?"""
    return bool(_engineering_checkpoints(db, workflow_id))


def _latest(rows: list[Checkpoint], status: CheckpointStatus) -> Checkpoint | None:
    matching = [c for c in rows if c.status is status]
    return max(matching, key=lambda c: c.created_at) if matching else None


def _run_artefacts(db: Session, workflow_id: uuid.UUID) -> list[Artefact]:
    artefacts = ArtefactService(db)
    lineages = {
        a.artefact_id
        for a in artefacts.get_for_workflow(workflow_id)
        if a.type == ArtefactType.ENGINEERING_RUN
    }
    return [artefacts.get_latest_version(lineage) for lineage in lineages]


def detect_stale_run(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    stale_after_seconds: int,
    now: datetime | None = None,
) -> StaleRun | None:
    """A workflow stuck in ``ENGINEERING_RUNNING`` whose run left no result and is old enough."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.current_state is not WorkflowState.ENGINEERING_RUNNING:
        return None
    rows = _engineering_checkpoints(db, workflow_id)
    started = _latest(rows, CheckpointStatus.VALID)
    if started is None:
        return None
    run_id = str((started.orchestrator_context or {}).get("run_id") or "")
    iteration = int((started.orchestrator_context or {}).get("iteration") or 1)
    recorded = {
        str(a.content.get("run_id")): str(a.content.get("status"))
        for a in ArtefactService(db).get_for_workflow(workflow_id)
        if a.type == ArtefactType.ENGINEERING_RUN
    }
    outcome = recorded.get(run_id) if run_id else None
    if outcome is not None and outcome != "FAILED":
        return None  # it ended (a dry run leaves the state as it is): not a crash
    if outcome == "FAILED":
        return StaleRun(run_id, started, iteration, failure_recorded=True)
    age = ((now or datetime.now(UTC)) - started.created_at).total_seconds()
    if age < stale_after_seconds:
        return None
    return StaleRun(run_id=run_id, checkpoint=started, iteration=iteration)


# ----- the budget -------------------------------------------------------------------------------


def _granted(db: Session, workflow_id: uuid.UUID, iteration: int) -> int:
    total = 0
    for event in AuditService(db).list_for_workflow(workflow_id):
        meta = event.event_metadata or {}
        if event.event_type is AuditEventType.HUMAN_APPROVAL and meta.get("event") == GRANT_EVENT:
            if meta.get("iteration") == iteration and isinstance(meta.get("additional"), int):
                total += max(0, meta["additional"])
    return total


@dataclass(frozen=True, slots=True)
class _Inspection:
    last_valid: Checkpoint
    context: dict[str, Any]
    iteration: int
    runs: list[Artefact]
    versions: int
    budget: ResumeBudget


def _inspect(db: Session, workflow_id: uuid.UUID, policy: PolicyEngine) -> _Inspection | None:
    """What the engineering run left behind: where it restarts, why it failed, how many resumes it
    has used. None when no run left a valid state. Reads only."""
    rows = _engineering_checkpoints(db, workflow_id)
    last_valid = _latest(rows, CheckpointStatus.VALID)
    if last_valid is None:
        return None
    failed = _latest(rows, CheckpointStatus.FAILED)
    context: dict[str, Any] = (
        dict(failed.orchestrator_context or {})
        if failed
        else _context_from_run_artefact(db, workflow_id, last_valid)
    )
    iteration = int((last_valid.orchestrator_context or {}).get("iteration") or 1)
    runs = [a for a in _run_artefacts(db, workflow_id) if a.content.get("iteration") == iteration]
    versions = sum(len(ArtefactService(db).get_history(a.artefact_id)) for a in runs)
    category, reason = context.get("category"), context.get("reason")
    message = context.get("message") or (failed.error_message if failed else None)
    budget = ResumeBudget(
        iteration=iteration,
        resumed=max(0, versions - 1),
        policy_limit=policy.engineering_retry().max_resumes,
        granted=_granted(db, workflow_id, iteration),
        hard_cap=MAX_ENGINEERING_RESUMES,
        last_failure=f"{category}.{reason}" if category else None,
        failed_step=context.get("failed_step"),
        failure_message=str(message) if message else None,
    )
    return _Inspection(last_valid, context, iteration, runs, versions, budget)


def resume_budget(db: Session, workflow_id: uuid.UUID, policy: PolicyEngine) -> ResumeBudget | None:
    """The workflow's resume budget (for lists and screens), or None if no engineering run began."""
    found = _inspect(db, workflow_id, policy)
    return None if found is None else found.budget


def resume_hints(code: str, budget: ResumeBudget | None = None) -> tuple[str, ...]:
    """Plain-language next steps for a refusal ``code`` (what to do, not what went wrong)."""
    if code == "max_resumes" and budget is not None:
        steps = ["Resuming again is unlikely to help until the cause of the failure is fixed."]
        if budget.raisable_by > 0:
            steps.append(
                f"Allow up to {budget.raisable_by} more resume(s) for this workflow only: the "
                "factory asks for your name and a reason and records both."
            )
        else:
            steps.append(
                f"The limit cannot be raised any further (the hard cap is {budget.hard_cap})."
            )
        if budget.policy_limit < budget.hard_cap:
            steps.append(
                "Or allow more resumes for every workflow: set engineering.max_resumes in "
                f"policies/retry_policy.yaml (at most {budget.hard_cap}), then restart the factory."
            )
        steps.append("Or start the story again as a new workflow (main menu: New workflow).")
        return tuple(steps)
    table = {
        "workflow_not_found": ("Check the id: /workflows lists the workflows you can resume.",),
        "not_failed": (
            "Only a failed workflow is resumed; this one is not. /status shows where it is, "
            "and /resume continues one that is waiting.",
        ),
        "run_in_progress": (
            "If the run is still going in another terminal, wait for it.",
            "If you know it is dead (the terminal, Docker or the database was stopped), the "
            "factory asks you to confirm that and then continues.",
        ),
        "no_last_valid_state": (
            "The failed run never reached a restart point, so there is nothing to continue from.",
            "Start the story again as a new workflow (main menu: New workflow).",
        ),
        "escalated": (
            "The failure asked for a person to decide. The factory asks for your name and a "
            "reason, records both, and then resumes.",
            "Read the failure above first: resuming without fixing its cause fails again.",
        ),
    }
    return table.get(code, ())


# ----- the decision -----------------------------------------------------------------------------


def _refuse_limit(found: _Inspection) -> ResumeRefusedError:
    b = found.budget
    return ResumeRefusedError(
        "max_resumes",
        f"the resume limit is reached ({b.resumed} of {b.limit} used): the engineering run has "
        f"failed {b.resumed + 1} times in a row (1 run and {b.resumed} resume(s))",
        hints=resume_hints("max_resumes", b),
        budget=b,
    )


def _decide(
    db: Session, workflow_id: uuid.UUID, policy: PolicyEngine, override: ResumeOverride | None
) -> _Inspection:
    """The refusals that depend on what the failed run left behind (not on the workflow's state).
    Reads only; raises ``ResumeRefusedError``."""
    found = _inspect(db, workflow_id, policy)
    if found is None:
        raise ResumeRefusedError(
            "no_last_valid_state",
            "no engineering run left a valid state to restart from",
            hints=resume_hints("no_last_valid_state"),
        )
    context = found.context
    action = RecommendedAction(
        context.get("recommended_action", RecommendedAction.HUMAN_INTERVENTION.value)
    )
    if action in NEEDS_OVERRIDE and override is None:
        raise ResumeRefusedError(
            "escalated",
            f"the failure ({context.get('category')}.{context.get('reason')}) needs a human "
            f"({action.value}): resume only with an explicit override (who and why)",
            hints=resume_hints("escalated"),
            budget=found.budget,
        )
    if found.budget.exhausted:
        raise _refuse_limit(found)
    return found


def check_resumable(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    policy: PolicyEngine,
    override: ResumeOverride | None = None,
) -> ResumeBudget | None:
    """Would a resume be refused? Changes nothing, so it can run before any push prompt or clone.

    Raises ``ResumeRefusedError`` with the same code a real resume would give; returns the budget
    otherwise. A workflow recorded as running is not judged here: whether its run is dead is
    decided when it is resumed.
    """
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise ResumeRefusedError(
            "workflow_not_found",
            "the workflow was not found",
            hints=resume_hints("workflow_not_found"),
        )
    if workflow.current_state is WorkflowState.ENGINEERING_RUNNING:
        return resume_budget(db, workflow_id, policy)
    if workflow.current_state is not WorkflowState.FAILED:
        raise ResumeRefusedError(
            "not_failed",
            f"only a FAILED workflow can be resumed, this one is {workflow.current_state.value}",
            hints=resume_hints("not_failed"),
        )
    return _decide(db, workflow_id, policy, override).budget


def grant_resumes(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    additional: int,
    by: str,
    reason: str,
    policy: PolicyEngine,
) -> ResumeBudget:
    """Allow ``additional`` more resumes of this workflow's failed run (only this workflow).

    Recorded on the audit trail with who and why, and counted from there, so it survives a
    restart. It can never lift the limit above the hard cap in code; asking for more than that
    leaves is refused. Does not commit.
    """
    if not by.strip() or not reason.strip():
        raise ValueError("raising the resume limit needs who (by) and why (reason)")
    if additional < 1:
        raise ValueError("a grant adds at least one resume")
    found = _inspect(db, workflow_id, policy)
    if found is None:
        raise ResumeRefusedError(
            "no_last_valid_state",
            "no engineering run left a valid state to restart from",
            hints=resume_hints("no_last_valid_state"),
        )
    budget = found.budget
    if additional > budget.raisable_by:
        raise ResumeRefusedError(
            "limit_not_raisable",
            f"the limit is {budget.limit} and the hard cap is {budget.hard_cap}: "
            f"{budget.raisable_by} more resume(s) is the most that can be allowed",
            budget=budget,
        )
    AuditService(db).record(
        workflow_id=workflow_id,
        event_type=AuditEventType.HUMAN_APPROVAL,
        actor_type=AuditActorType.HUMAN,
        actor_id=by,
        metadata={
            "event": GRANT_EVENT,
            "step": "engineering",
            "iteration": budget.iteration,
            "additional": additional,
            "previous_limit": budget.limit,
            "new_limit": budget.limit + additional,
            "reason": reason,
        },
    )
    return ResumeBudget(
        iteration=budget.iteration,
        resumed=budget.resumed,
        policy_limit=budget.policy_limit,
        granted=budget.granted + additional,
        hard_cap=budget.hard_cap,
        last_failure=budget.last_failure,
        failed_step=budget.failed_step,
        failure_message=budget.failure_message,
    )


def prepare_resume(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    policy: PolicyEngine,
    override: ResumeOverride | None = None,
    stale_after_seconds: int = 3600,
    now: datetime | None = None,
    record_resumed_event: bool = True,
) -> ResumePlan:
    """Check that the engineering step may be resumed and return the workflow to its last valid
    state. Raises ``ResumeRefusedError`` (workflow untouched) when it may not. Does not commit."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise ResumeRefusedError(
            "workflow_not_found",
            "the workflow was not found",
            hints=resume_hints("workflow_not_found"),
        )
    audit = AuditService(db)
    was_stale = False

    if workflow.current_state is WorkflowState.ENGINEERING_RUNNING:
        stale = detect_stale_run(db, workflow_id, stale_after_seconds=stale_after_seconds, now=now)
        if stale is None:
            raise ResumeRefusedError(
                "run_in_progress",
                "the workflow is ENGINEERING_RUNNING and its run does not look dead; "
                "resume is refused so two runs cannot work on it at once",
                hints=resume_hints("run_in_progress"),
            )
        _record_interrupted_run(db, workflow, stale)
        was_stale = True
    elif workflow.current_state is not WorkflowState.FAILED:
        raise ResumeRefusedError(
            "not_failed",
            f"only a FAILED workflow can be resumed, this one is {workflow.current_state.value}",
            hints=resume_hints("not_failed"),
        )

    found = _decide(db, workflow_id, policy, override)
    last_valid, context, iteration = found.last_valid, found.context, found.iteration
    runs, versions = found.runs, found.versions
    previous = max(runs, key=lambda a: a.created_at) if runs else None

    machine = WorkflowStateMachine([make_audit_listener(db, actor_id=RESUME_ACTOR)])
    machine.restore_from_failed(db, workflow, last_valid.state)
    if record_resumed_event:
        audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.WORKFLOW_RESUMED,
            actor_type=AuditActorType.HUMAN if override else AuditActorType.SYSTEM,
            actor_id=override.by if override else RESUME_ACTOR,
            metadata={
                "step": "engineering",
                "iteration": iteration,
                "restored_state": last_valid.state.value,
                "resumed_from_checkpoint_id": str(last_valid.checkpoint_id),
                "failed_run_id": context.get("run_id"),
                "failure": {
                    k: context.get(k) for k in ("category", "reason", "recommended_action")
                },
                "resume_number": versions,
                "stale_run_recovered": was_stale,
                "override": (
                    {"by": override.by, "reason": override.reason} if override is not None else None
                ),
            },
        )
    logger.info(
        "engineering resume prepared workflow_id=%s iteration=%d state=%s override=%s",
        workflow_id,
        iteration,
        last_valid.state.value,
        override is not None,
    )
    return ResumePlan(
        workflow_id=workflow_id,
        iteration=iteration,
        restored_state=last_valid.state,
        previous_run_artefact_id=str(previous.artefact_id) if previous else None,
        resume_number=versions,
        override=override,
        was_stale=was_stale,
    )


def _context_from_run_artefact(
    db: Session, workflow_id: uuid.UUID, last_valid: Checkpoint
) -> dict[str, Any]:
    """The failure details from the run's artefact, for when its FAILED checkpoint was not
    written. With neither, the failure is unknown, so the caller treats it as needing a human."""
    run_id = (last_valid.orchestrator_context or {}).get("run_id")
    for artefact in _run_artefacts(db, workflow_id):
        content = artefact.content
        if content.get("run_id") == run_id and content.get("status") == "FAILED":
            failure = content.get("failure") or {}
            escalation = content.get("escalation") or {}
            return {
                "category": failure.get("category"),
                "reason": failure.get("reason"),
                "recommended_action": escalation.get("recommended_action")
                or failure.get("recommended_action"),
                "run_id": run_id,
            }
    return {}


def close_dead_executions(
    db: Session, workflow_id: uuid.UUID, agent_type: str, *, stage: str, last_valid_state: str
) -> list[str]:
    """Close the ``RUNNING`` executions of a run that is presumed dead, as failed attempts.

    A killed process cannot mark its own execution failed, so the row would stay ``RUNNING``
    for ever (and a cost summary would show the run as in progress). The attempt is recorded as an
    interrupted failure; its tokens and cost, if the run recorded any, stay as they are.
    """
    service = AgentExecutionService(db)
    closed: list[str] = []
    for execution in db.scalars(
        select(AgentExecution).where(
            AgentExecution.workflow_id == workflow_id,
            AgentExecution.agent_type == agent_type,
            AgentExecution.status == AgentExecutionStatus.RUNNING,
        )
    ):
        service.fail(
            execution,
            "INTERRUPTED: the run left no result and is presumed dead "
            "(process crashed or was killed)",
            category="INTERRUPTED",
            details={"stage": stage, "last_valid_state": last_valid_state},
        )
        closed.append(str(execution.execution_id))
    return closed


def _record_interrupted_run(db: Session, workflow: Workflow, stale: StaleRun) -> None:
    """The presumed-dead run left no record: write one, then fail the workflow properly."""
    close_dead_executions(
        db,
        workflow.workflow_id,
        "engineer",
        stage="engineering",
        last_valid_state=stale.checkpoint.state.value,
    )
    if stale.failure_recorded:  # its failure is already stored: only the state is missing
        machine = WorkflowStateMachine([make_audit_listener(db, actor_id=ACTOR_ID)])
        machine.transition(db, workflow, WorkflowState.FAILED)
        return
    info = EngineeringFailure(
        category=EngineeringCategory.INTERRUPTED,
        reason=FailureReason.UNSPECIFIED,
        retryable=True,
        step="unknown",
        message="the run left no result and is presumed dead (process crashed or was killed)",
        recommended_action=RecommendedAction.RETRY,
        cause="stale ENGINEERING_RUNNING",
        source_category="INTERRUPTED",
    )
    refs = [uuid.UUID(str(r)) for r in (stale.checkpoint.artefact_refs or [])]
    story = design = None
    for row_id in refs:
        artefact = db.get(Artefact, row_id)
        if artefact is None:
            continue
        if artefact.type == ArtefactType.USER_STORY:
            story = artefact
        elif artefact.type == ArtefactType.DESIGN:
            design = artefact
    artefacts = ArtefactService(db)
    run_artefact_id: str | None = None
    if story is not None and design is not None:
        content = {
            "schema": RUN_ARTEFACT_SCHEMA,
            "run_id": stale.run_id,
            "iteration": stale.iteration,
            "status": "FAILED",
            "failed_phase": "unknown",
            "error_category": "INTERRUPTED",
            "failure": info.summary(),
            "retries": {"total": 0, "attempts": []},
            "escalation": {"needs_human_intervention": False, "recommended_action": "RETRY"},
            "last_valid_state": stale.checkpoint.state.value,
            "traceability": {
                "story_artefact_id": str(story.artefact_id),
                "design_artefact_id": str(design.artefact_id),
            },
        }
        run = artefacts.create(
            workflow.workflow_id,
            ArtefactType.ENGINEERING_RUN,
            content,
            produced_by=RESUME_ACTOR,
            status=ArtefactStatus.DRAFT,
            parent_ids=[story.artefact_id, design.artefact_id],
            actor_type=AuditActorType.SYSTEM,
        )
        run_artefact_id = str(run.artefact_id)
    AuditService(db).record(
        workflow_id=workflow.workflow_id,
        event_type=AuditEventType.FAILURE,
        actor_type=AuditActorType.SYSTEM,
        actor_id=RESUME_ACTOR,
        metadata={
            "event": "run_presumed_dead",
            "run_id": stale.run_id,
            "iteration": stale.iteration,
            "failure_category": info.category.value,
            "recommended_action": info.recommended_action.value,
            "run_artefact_id": run_artefact_id,
        },
    )
    checkpoint = CheckpointService(db).create(
        workflow.workflow_id,
        state=workflow.current_state,
        status=CheckpointStatus.FAILED,
        artefact_refs=[a.id for a in (story, design) if a is not None],
        iteration_count=workflow.iteration_count,
        error_message=info.message,
        orchestrator_context={
            "step": "engineering",
            "run_id": stale.run_id,
            "iteration": stale.iteration,
            "category": info.category.value,
            "reason": info.reason.value,
            "recommended_action": info.recommended_action.value,
            "needs_human_intervention": False,
            "last_valid_state": stale.checkpoint.state.value,
            "run_artefact_id": run_artefact_id,
        },
    )
    stamp_checkpoint(db, checkpoint)
    machine = WorkflowStateMachine([make_audit_listener(db, actor_id=ACTOR_ID)])
    machine.transition(db, workflow, WorkflowState.FAILED)


# ----- the entry point ----------------------------------------------------------------------------


def resume_engineering(
    workflow_id: uuid.UUID,
    *,
    deps: EngineeringDeps,
    options: EngineeringRunOptions | None = None,
    override: ResumeOverride | None = None,
    assume_dead: bool = False,
) -> EngineeringRunResult:
    """Resume the engineering step of a failed (or crashed) workflow. May raise
    ``ResumeRefusedError``; otherwise returns the new run's result like ``run_engineering``.

    ``assume_dead``: a person says the run recorded as running is dead (its process, Docker or the
    database went away), so it is not waited for until it is an hour old. It needs an ``override``
    (who and why), which the resume records. Two runs on one workflow are what the wait prevents;
    only call this on a person's word."""
    if assume_dead and override is None:
        raise ValueError("declaring a run dead needs who decided it and why (an override)")
    plan = prepare_resume(
        deps.db,
        workflow_id,
        policy=deps.policy,
        override=override,
        stale_after_seconds=0 if assume_dead else deps.stale_after_seconds,
    )
    deps.db.commit()
    return run_engineering(workflow_id, plan.iteration, deps=deps, options=options)


def latest_resumable_failure(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The newest FAILED engineering checkpoint's context (for APIs and reports), if any."""
    row = db.scalars(
        select(Checkpoint)
        .where(Checkpoint.workflow_id == workflow_id, Checkpoint.status == CheckpointStatus.FAILED)
        .order_by(Checkpoint.created_at.desc())
    ).first()
    context = dict(row.orchestrator_context or {}) if row is not None else {}
    return context if context.get("step") == "engineering" else None
