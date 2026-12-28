"""Workflow state machine.

Domain-level, LangGraph-independent state transition validation for
``Workflow.current_state``. See ``transitions.py`` for the authoritative
transition map and ``machine.py`` for the ``WorkflowStateMachine`` API.
"""

from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.machine import TransitionListener, WorkflowStateMachine
from gtaf_factory.orchestrator.state_machine.states import WorkflowState
from gtaf_factory.orchestrator.state_machine.transitions import (
    ALLOWED_TRANSITIONS,
    RESTORABLE_FROM_FAILED,
    get_allowed_targets,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "InvalidWorkflowTransitionError",
    "RESTORABLE_FROM_FAILED",
    "TransitionListener",
    "WorkflowState",
    "WorkflowStateMachine",
    "get_allowed_targets",
    "make_audit_listener",
]
