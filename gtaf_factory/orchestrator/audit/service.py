"""Application-level audit trail service.

``AuditService`` is the only application-level entry point for writing to
``AuditEvent``. It exposes append/query behaviour only — there is
deliberately no ``update``/``delete`` method, so the audit trail is
"immutable-style" at the application layer. Nothing prevents a raw
``db.query(AuditEvent).update(...)`` at the SQLAlchemy layer: the design
relies on application discipline rather than a database-level
trigger/permission scheme (see ``docs/architecture.md``, "Audit
immutability").
"""

import uuid
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import scrub, scrub_obj
from gtaf_factory.orchestrator.audit.exceptions import WorkflowNotFoundError


class AuditService:
    """Records and retrieves append-only ``AuditEvent`` rows."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def record(
        self,
        workflow_id: uuid.UUID,
        event_type: AuditEventType,
        actor_type: AuditActorType,
        actor_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AuditEvent:
        """Append a single audit event. Does not commit — caller owns the transaction."""
        if self._db.get(Workflow, workflow_id) is None:
            raise WorkflowNotFoundError(workflow_id)

        event = AuditEvent(
            workflow_id=workflow_id,
            event_type=event_type,
            actor_type=actor_type,
            actor_id=scrub(actor_id) if actor_id is not None else None,
            # whatever a caller put in, no token-shaped string reaches the trail
            event_metadata=scrub_obj(metadata) if metadata is not None else None,
        )
        self._db.add(event)
        self._db.flush()
        return event

    def list_for_workflow(self, workflow_id: uuid.UUID) -> list[AuditEvent]:
        """Return every audit event for a workflow, in true insertion (chronological) order.

        Ordered by ``sequence`` (a DB identity column), not ``timestamp``
        — see the ``AuditEvent.sequence`` docstring for why ``timestamp``
        alone cannot distinguish events written in the same transaction.
        """
        return (
            self._db.query(AuditEvent)
            .filter(AuditEvent.workflow_id == workflow_id)
            .order_by(AuditEvent.sequence)
            .all()
        )

    def list_for_artefact(self, artefact_id: uuid.UUID) -> list[AuditEvent]:
        """Return audit events whose metadata references the given artefact lineage id.

        Artefact-related events store ``artefact_id`` inside the JSONB
        ``metadata`` column (there is no dedicated ``artefact_id`` column on
        ``AuditEvent``; a JSONB filter is enough for the query volume).
        """
        str_id = str(artefact_id)
        return (
            self._db.query(AuditEvent)
            .filter(AuditEvent.event_metadata["artefact_id"].astext == str_id)
            .order_by(AuditEvent.sequence)
            .all()
        )
