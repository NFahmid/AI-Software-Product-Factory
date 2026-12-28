"""Evaluate the CI gate for a workflow from what is stored, and refuse transitions it forbids.

Everything here is read-only against the artefact store, except ``record_gate_rejection``
(one audit event). The decision itself is the pure ``gtaf_factory.validation_engine.gate.evaluate_ci_gate``;
this module only finds its inputs:

* **The iteration being gated** is the ``iteration`` of the workflow's latest ``ENGINEERING_RUN``
  artefact. (``Workflow.iteration_count`` is not used: nothing increments it yet, and engineering
  iterations are numbered from 1.) A caller may name an iteration explicitly.
* **The CI result** is the newest version of the workflow's ``CI_RESULT`` lineage recorded for
  that iteration. If none was recorded for it, the newest result of any iteration is handed to
  the gate, which then reports it as stale; if there is none at all, the gate reports it missing.
* **The engineering run** that result must have judged: the one found above, at its latest
  version. A CI result written before the run was resumed or replaced is stale.

The decision is recomputed from the stored artefacts every time. It is never read back from a
flag or an audit record, so it cannot go out of date or be forged by writing an event.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.validation_engine.gate import GateDecision, GatePolicy, evaluate_ci_gate

GUARD_ACTOR_ID = "ci_gate"

#: Entering either of these requires a passed gate for the current iteration.
CI_GATED_STATES: frozenset[WorkflowState] = frozenset(
    {WorkflowState.REVIEW_RUNNING, WorkflowState.REVIEW_PASSED}
)


class CiGateNotPassedError(Exception):
    """The CI gate did not pass; ``decision`` says why (outcome, blocking checks, category)."""

    def __init__(self, workflow_id: uuid.UUID, decision: GateDecision) -> None:
        self.workflow_id = workflow_id
        self.decision = decision
        super().__init__(
            f"CI gate not passed for workflow {workflow_id} iteration {decision.iteration}: "
            f"{decision.outcome.value}: {decision.reason}"
        )


def gate_policy_from_engine(engine: PolicyEngine) -> GatePolicy:
    """The gate's settings from ``policies/retry_policy.yaml`` (``ci_gate``)."""
    return GatePolicy(
        required_timeout_correctable=engine.ci_gate().required_timeout == "correctable"
    )


def _iteration_of(artefact: Artefact) -> int | None:
    value = artefact.content.get("iteration")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def current_engineering_run(
    artefacts: ArtefactService, workflow_id: uuid.UUID, iteration: int | None = None
) -> Artefact | None:
    """The latest version of the engineering run for ``iteration`` (default: the highest one)."""
    lineages = {
        a.artefact_id
        for a in artefacts.get_for_workflow(workflow_id)
        if a.type is ArtefactType.ENGINEERING_RUN
    }
    rows = [artefacts.get_latest_version(lineage) for lineage in lineages]
    candidates = [(r, _iteration_of(r)) for r in rows]
    candidates = [(r, it) for r, it in candidates if it is not None]
    if iteration is not None:
        candidates = [(r, it) for r, it in candidates if it == iteration]
    if not candidates:
        return None
    return max(candidates, key=lambda pair: (pair[1], pair[0].created_at, pair[0].version))[0]


def ci_result_for_iteration(
    artefacts: ArtefactService, workflow_id: uuid.UUID, iteration: int
) -> Artefact | None:
    """Newest ``CI_RESULT`` version recorded for ``iteration``; else the newest of any."""
    rows = [a for a in artefacts.get_for_workflow(workflow_id) if a.type is ArtefactType.CI_RESULT]
    if not rows:
        return None
    mine = [r for r in rows if r.content.get("iteration") == iteration]
    return max(mine or rows, key=lambda r: (r.version, r.created_at))


def evaluate_workflow_gate(
    db: Session,
    workflow_id: uuid.UUID,
    iteration: int | None = None,
    policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
) -> GateDecision:
    """The gate's decision for ``workflow_id`` (current iteration unless one is named)."""
    artefacts = ArtefactService(db)
    run = current_engineering_run(artefacts, workflow_id, iteration)
    if run is None:
        return evaluate_ci_gate(None, expected_iteration=None, policy=policy)
    gated_iteration = _iteration_of(run)
    ci = ci_result_for_iteration(artefacts, workflow_id, gated_iteration or 0)
    return evaluate_ci_gate(
        ci.content if ci is not None else None,
        expected_iteration=gated_iteration,
        artefact_id=str(ci.artefact_id) if ci is not None else None,
        artefact_version=ci.version if ci is not None else None,
        expected_engineering_run=(str(run.artefact_id), run.version),
        policy=policy,
    )


def assert_ci_gate_passed(
    db: Session,
    workflow_id: uuid.UUID,
    iteration: int | None = None,
    policy: GatePolicy = GatePolicy(),  # noqa: B008 - frozen, immutable default
) -> GateDecision:
    """Raise ``CiGateNotPassedError`` unless the gate passes; return the passed decision.

    For anything that must not act on code CI has not cleared (the Draft MR creation calls
    this). ``iteration`` defaults to the current one.
    """
    decision = evaluate_workflow_gate(db, workflow_id, iteration, policy)
    if not decision.passed:
        raise CiGateNotPassedError(workflow_id, decision)
    return decision


def record_gate_rejection(
    db: Session,
    workflow: Workflow,
    from_state: WorkflowState,
    to_state: WorkflowState,
    decision: GateDecision,
) -> None:
    """Audit a transition the gate refused, and commit it.

    Committed on purpose: the caller is about to see an exception, and an unrelated rollback of
    its own work must not erase the record that someone tried to get past the gate. The workflow
    row is untouched.
    """
    metadata: dict[str, Any] = {
        "event": "ci_gate_transition_rejected",
        "workflow_id": str(workflow.workflow_id),
        "from_state": str(from_state),
        "to_state": str(to_state),
        "decision": decision.to_dict(),
    }
    AuditService(db).record(
        workflow_id=workflow.workflow_id,
        event_type=AuditEventType.FAILURE,
        actor_type=AuditActorType.SYSTEM,
        actor_id=GUARD_ACTOR_ID,
        metadata=metadata,
    )
    db.commit()
