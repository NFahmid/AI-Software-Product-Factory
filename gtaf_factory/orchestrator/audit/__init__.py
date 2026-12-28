"""Application-level audit trail service.

See ``gtaf_factory.orchestrator.audit.service.AuditService`` for the entry point.
"""

from gtaf_factory.orchestrator.audit.exceptions import WorkflowNotFoundError
from gtaf_factory.orchestrator.audit.service import AuditService

__all__ = ["AuditService", "WorkflowNotFoundError"]
