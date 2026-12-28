"""Wires the state machine's transition-listener hook to ``AuditService``.

`WorkflowStateMachine` is deliberately free of any dependency on the
audit service. This thin adapter module exists instead of importing `AuditService` from `machine.py` directly, so
the state machine still has no import-time dependency on the audit
package — only whoever constructs a machine for real use opts into audit
recording by attaching this listener.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.state_machine.machine import TransitionListener
from gtaf_factory.orchestrator.state_machine.states import WorkflowState


def make_audit_listener(
    db: Session,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_id: str | None = None,
    extra_metadata: Mapping[str, Any] | None = None,
) -> TransitionListener:
    """Build a `TransitionListener` that records a STATE_TRANSITIONED audit event.

    Usage: ``machine.add_listener(make_audit_listener(db))`` before calling
    ``machine.transition(...)``. Uses the same ``db`` session as the
    transition itself, so the state change and its audit event share one
    transaction.
    ``extra_metadata`` is added to every event this listener records (for example the id of the
    CI result that decided the transition).
    """

    def listener(workflow: Workflow, from_state: WorkflowState, to_state: WorkflowState) -> None:
        audit = AuditService(db)
        audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.STATE_TRANSITIONED,
            actor_type=actor_type,
            actor_id=actor_id,
            metadata={
                "from_state": str(from_state),
                "to_state": str(to_state),
                "workflow_id": str(workflow.workflow_id),
                **(extra_metadata or {}),
            },
        )

    return listener
