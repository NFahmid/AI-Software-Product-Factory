"""Re-run only the CI step of a workflow whose CI could not run.

When CI fails because the *sandbox* failed (Docker was unavailable, a mount was refused, ...) and
not because the code failed a check, no CI result is recorded: the gate blocks the workflow with
``CI_RESULT_MISSING`` and the workflow ends ``FAILED``. The code on the branch was never judged.
Resuming the engineering run would throw away a good commit and pay for the coding agent again.

This module lets a person re-run just the CI step for the commit that is already pushed:

* ``check_ci_rerun`` says whether that is allowed, without changing anything. It is allowed only
  when the workflow is ``FAILED``, its latest failure was recorded by the CI step, **no CI result
  judged the current engineering run** (a real verdict is never overturned by a re-run), the run
  records the pushed branch and commit, and it has not been re-run too often already;
* ``prepare_ci_rerun`` moves the workflow back to ``CI_RUNNING`` through the state machine's
  audited ``restore_for_ci_rerun`` and records who asked and why. The delivery graph then enters
  at its ``ci`` node, which validates the same commit (a fresh clone of the pushed branch).

Nothing here runs a check, calls a model or touches the remote.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Final

from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.ci.gate_guard import ci_result_for_iteration, current_engineering_run
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine, make_audit_listener

RERUN_ACTOR: Final = "ci_rerun"
#: How many times one workflow's CI step may be re-run after a failure that gave no verdict.
MAX_CI_RERUNS: Final = 3
_STEP: Final = "ci"


class CiRerunRefusedError(Exception):
    """The CI step may not be re-run; ``code`` is stable, the message says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CiRerunPlan:
    workflow_id: uuid.UUID
    iteration: int
    branch: str
    commit_sha: str
    #: Why the CI step failed the last time (redacted; for the person's information).
    last_error: str | None
    #: How many re-runs this workflow has had before this one.
    earlier_reruns: int


def _ci_checkpoints(db: Session, workflow_id: uuid.UUID) -> list[Checkpoint]:
    rows = CheckpointService(db).list_for_workflow(workflow_id)
    return [c for c in rows if (c.orchestrator_context or {}).get("step") == _STEP]


def _earlier_reruns(rows: list[Checkpoint]) -> int:
    return sum(1 for c in rows if (c.orchestrator_context or {}).get("rerun") is True)


def check_ci_rerun(db: Session, workflow_id: uuid.UUID) -> CiRerunPlan:
    """The plan for re-running CI, or ``CiRerunRefusedError``. Changes nothing."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None:
        raise CiRerunRefusedError("workflow_not_found", "the workflow was not found")
    if workflow.current_state is not WorkflowState.FAILED:
        raise CiRerunRefusedError(
            "not_failed", f"only a FAILED workflow, this one is {workflow.current_state.value}"
        )
    rows = _ci_checkpoints(db, workflow_id)
    failures = [c for c in rows if c.status is CheckpointStatus.FAILED]
    if not failures:
        raise CiRerunRefusedError("not_a_ci_failure", "the workflow did not fail in the CI step")
    last = max(rows, key=lambda c: c.created_at)
    if last.status is not CheckpointStatus.FAILED:
        raise CiRerunRefusedError("not_a_ci_failure", "the last CI checkpoint is not a failure")
    context = last.orchestrator_context or {}

    artefacts = ArtefactService(db)
    run = current_engineering_run(artefacts, workflow_id)
    iteration = run.content.get("iteration") if run is not None else None
    if run is None or not isinstance(iteration, int):
        raise CiRerunRefusedError("no_run", "the workflow has no engineering run to validate")
    branch, commit = run.content.get("branch"), run.content.get("commit_sha")
    if not (isinstance(branch, str) and branch and isinstance(commit, str) and commit):
        raise CiRerunRefusedError(
            "not_pushed", "the engineering run does not record a pushed branch and commit"
        )
    if context.get("iteration") != iteration:
        raise CiRerunRefusedError(
            "stale_failure", "the CI failure is for an older iteration than the current run"
        )
    judged = ci_result_for_iteration(artefacts, workflow_id, iteration)
    if (
        judged is not None
        and judged.content.get("iteration") == iteration
        and judged.content.get("source_engineering_run_id") == str(run.artefact_id)
        and judged.content.get("source_engineering_run_version") == run.version
    ):
        raise CiRerunRefusedError(
            "has_verdict",
            "CI already judged this commit; a verdict is not overturned by a re-run "
            "(send the work back for a correction instead)",
        )
    earlier = _earlier_reruns(rows)
    if earlier >= MAX_CI_RERUNS:
        raise CiRerunRefusedError(
            "too_many", f"CI was already re-run {earlier} times for this workflow"
        )
    error = context.get("error")
    return CiRerunPlan(
        workflow_id=workflow_id,
        iteration=iteration,
        branch=branch,
        commit_sha=commit,
        last_error=str(error)[:500] if error else None,
        earlier_reruns=earlier,
    )


def prepare_ci_rerun(db: Session, workflow_id: uuid.UUID, *, by: str) -> CiRerunPlan:
    """Check, then return the workflow to ``CI_RUNNING`` (audited). Does not commit."""
    plan = check_ci_rerun(db, workflow_id)
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None  # noqa: S101 - check_ci_rerun found it
    machine = WorkflowStateMachine([make_audit_listener(db, actor_id=RERUN_ACTOR)])
    machine.restore_for_ci_rerun(db, workflow)
    AuditService(db).record(
        workflow_id=workflow_id,
        event_type=AuditEventType.WORKFLOW_RESUMED,
        actor_type=AuditActorType.HUMAN,
        actor_id=by,
        metadata={
            "step": _STEP,
            "iteration": plan.iteration,
            "restored_state": WorkflowState.CI_RUNNING.value,
            "branch": plan.branch,
            "commit_sha": plan.commit_sha,
            "failure": plan.last_error,
            "rerun_number": plan.earlier_reruns + 1,
        },
    )
    CheckpointService(db).create(
        workflow_id,
        WorkflowState.CI_RUNNING,
        iteration_count=workflow.iteration_count,
        orchestrator_context={
            "step": _STEP,
            "iteration": plan.iteration,
            "rerun": True,
            "commit_sha": plan.commit_sha,
        },
        record_audit_event=False,
    )
    return plan


__all__ = [
    "MAX_CI_RERUNS",
    "CiRerunPlan",
    "CiRerunRefusedError",
    "check_ci_rerun",
    "prepare_ci_rerun",
]
