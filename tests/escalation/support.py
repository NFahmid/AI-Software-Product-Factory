"""Builders for the iteration-limit and escalation tests."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine

HUMAN = "dana.reviewer@example.com"


def make_workflow(
    db: Session,
    state: WorkflowState,
    *,
    iteration_count: int = 0,
    granted_iterations: int = 0,
) -> Workflow:
    """A workflow put straight into ``state`` (test set-up only; the code uses the machine)."""
    workflow = Workflow(
        name="Escalation tests",
        created_by="tests@example.com",
        current_state=state,
        iteration_count=iteration_count,
        granted_iterations=granted_iterations,
    )
    db.add(workflow)
    db.flush()
    return workflow


def machine(db: Session, max_engineering_iterations: int = 3) -> WorkflowStateMachine:
    return WorkflowStateMachine(
        [make_audit_listener(db)], max_engineering_iterations=max_engineering_iterations
    )


def make_resolution(
    db: Session,
    workflow: Workflow | uuid.UUID,
    decision: ApprovalDecision,
    *,
    approved_by: str = HUMAN,
    approval_type: ApprovalType = ApprovalType.INTERVENTION_RESOLUTION,
    **extra: Any,
) -> Approval:
    workflow_id = workflow.workflow_id if isinstance(workflow, Workflow) else workflow
    approval = Approval(
        workflow_id=workflow_id,
        approval_type=approval_type,
        decision=decision,
        approved_by=approved_by,
        **extra,
    )
    db.add(approval)
    db.flush()
    return approval
