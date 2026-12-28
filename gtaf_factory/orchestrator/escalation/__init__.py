"""Escalation of the correction loop to a human.

``EscalationService`` stores the deterministic escalation report and moves the workflow to
``HUMAN_INTERVENTION_REQUIRED``; the iteration limit and the guards around that state are in
``gtaf_factory.orchestrator.state_machine.intervention``. See docs/architecture.md, correction loop.
"""

from gtaf_factory.orchestrator.escalation.report import EscalationReportError, build_report_content
from gtaf_factory.orchestrator.escalation.service import (
    EscalationError,
    EscalationReason,
    EscalationResult,
    EscalationService,
)

__all__ = [
    "EscalationError",
    "EscalationReason",
    "EscalationReportError",
    "EscalationResult",
    "EscalationService",
    "build_report_content",
]
