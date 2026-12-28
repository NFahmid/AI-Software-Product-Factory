"""Application-level checkpoint service.

``CheckpointService`` is the only application-level entry point for
creating and retrieving ``Checkpoint`` rows.

A checkpoint is a durable snapshot of "where a workflow was" at a
meaningful point — its state, which artefacts existed, and small
orchestrator context — so ``resume_workflow`` (in
``gtaf_factory.orchestrator.workflows.service``) can pick up from the last known-good
point instead of restarting from ``NEW``. Checkpoints are append-only,
like ``Artefact`` versions and ``AuditEvent`` rows: creating a new one
never touches a previous row. A failed attempt gets its own
``status=FAILED`` row rather than overwriting the last valid one, so the
last valid checkpoint is never destroyed by a subsequent failure.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.exceptions import (
    NoResumableCheckpointError,
    WorkflowNotFoundError,
)


class CheckpointService:
    """Create and retrieve ``Checkpoint`` rows for a workflow."""

    def __init__(self, db: Session) -> None:
        self._db = db
        self._audit = AuditService(db)

    def create(
        self,
        workflow_id: uuid.UUID,
        state: WorkflowState,
        status: CheckpointStatus = CheckpointStatus.VALID,
        artefact_refs: list[uuid.UUID] | None = None,
        orchestrator_context: dict[str, Any] | None = None,
        iteration_count: int = 0,
        error_message: str | None = None,
        actor_type: AuditActorType = AuditActorType.SYSTEM,
        record_audit_event: bool = True,
    ) -> Checkpoint:
        """Persist a new checkpoint row for ``workflow_id``.

        Does not call ``db.commit()`` — the caller owns the transaction
        boundary, consistent with every other persistence service. Records a
        ``CHECKPOINT_CREATED`` audit event in the same session/transaction
        unless ``record_audit_event=False`` (used when the caller already
        emits a more specific event, e.g. ``WORKFLOW_RESUMED``, and a
        second, redundant ``CHECKPOINT_CREATED`` event for the same
        action would add noise rather than information).
        """
        if self._db.get(Workflow, workflow_id) is None:
            raise WorkflowNotFoundError(workflow_id)

        checkpoint = Checkpoint(
            workflow_id=workflow_id,
            state=state,
            status=status,
            artefact_refs=[str(ref) for ref in artefact_refs] if artefact_refs else None,
            orchestrator_context=orchestrator_context,
            iteration_count=iteration_count,
            error_message=error_message,
        )
        self._db.add(checkpoint)
        self._db.flush()

        if record_audit_event:
            self._audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.CHECKPOINT_CREATED,
                actor_type=actor_type,
                metadata={
                    "checkpoint_id": str(checkpoint.checkpoint_id),
                    "state": str(state),
                    "status": str(status),
                },
            )
        return checkpoint

    def get_latest_valid(self, workflow_id: uuid.UUID) -> Checkpoint:
        """Return the most recently created ``VALID`` checkpoint for a workflow.

        Raises ``NoResumableCheckpointError`` if none exists — callers
        (``resume_workflow``) must not silently fall back to restarting
        the workflow from ``NEW``.
        """
        checkpoint = self._db.scalars(
            select(Checkpoint)
            .where(
                Checkpoint.workflow_id == workflow_id,
                Checkpoint.status == CheckpointStatus.VALID,
            )
            .order_by(Checkpoint.created_at.desc())
            .limit(1)
        ).first()
        if checkpoint is None:
            raise NoResumableCheckpointError(workflow_id)
        return checkpoint

    def list_for_workflow(self, workflow_id: uuid.UUID) -> list[Checkpoint]:
        """Return every checkpoint for a workflow, oldest first."""
        return list(
            self._db.scalars(
                select(Checkpoint)
                .where(Checkpoint.workflow_id == workflow_id)
                .order_by(Checkpoint.created_at)
            )
        )
