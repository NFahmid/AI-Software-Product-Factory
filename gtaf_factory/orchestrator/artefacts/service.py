"""Application-level artefact store.

``ArtefactService`` is the normal application-level entry point for every
artefact operation (create, version, link, retrieve). Business logic
(version numbering, content hashing, parent validation, audit recording)
lives here, not on the ``Artefact`` ORM model or scattered through future
agent code. The versioning and lineage design it implements:

Every artefact row belongs to a **lineage**, identified by
``Artefact.artefact_id`` (stable across versions) as distinct from
``Artefact.id`` (unique per row/version) — this service is the layer
around that schema. A new version is
always a new row; existing rows are never updated or deleted.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEventType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import scrub_obj
from gtaf_factory.orchestrator.artefacts.exceptions import (
    ArtefactNotFoundError,
    InvalidParentArtefactError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.artefacts.hashing import calculate_content_hash
from gtaf_factory.orchestrator.audit.service import AuditService


class ArtefactService:
    """Create, version, link, and retrieve ``Artefact`` rows."""

    def __init__(self, db: Session) -> None:
        self._db = db
        self._audit = AuditService(db)

    # -- creation ----------------------------------------------------------

    def create(
        self,
        workflow_id: uuid.UUID,
        type: ArtefactType,
        content: dict[str, Any],
        produced_by: str,
        status: ArtefactStatus = ArtefactStatus.DRAFT,
        parent_ids: list[uuid.UUID] | None = None,
        model_provider: str | None = None,
        prompt_version: str | None = None,
        execution_id: uuid.UUID | None = None,
        actor_type: AuditActorType = AuditActorType.AGENT,
    ) -> Artefact:
        """Create a brand-new artefact lineage at version 1.

        Validates the workflow and any parent artefacts exist before
        writing anything, computes the content hash, persists the
        artefact, and records an ``ARTEFACT_CREATED`` audit event in the
        same flush. Does not call ``db.commit()``; the
        caller owns the transaction boundary, consistent with
        ``WorkflowStateMachine`` and the rest of the persistence
        layer.
        """
        self._require_workflow(workflow_id)
        validated_parent_ids = self._require_parents(parent_ids, workflow_id)
        content = scrub_obj(content)  # no token-shaped string is ever stored

        artefact = Artefact(
            workflow_id=workflow_id,
            type=type,
            version=1,
            content=content,
            status=status,
            parent_ids=[str(pid) for pid in validated_parent_ids] or None,
            produced_by=produced_by,
            model_provider=model_provider,
            prompt_version=prompt_version,
            execution_id=execution_id,
            content_hash=calculate_content_hash(content),
        )
        self._db.add(artefact)
        self._db.flush()

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.ARTEFACT_CREATED,
            actor_type=actor_type,
            actor_id=produced_by,
            metadata={
                "artefact_id": str(artefact.artefact_id),
                "artefact_type": str(type),
                "version": 1,
                "content_hash": artefact.content_hash,
            },
        )
        return artefact

    def create_version(
        self,
        artefact_id: uuid.UUID,
        content: dict[str, Any],
        produced_by: str,
        status: ArtefactStatus = ArtefactStatus.DRAFT,
        model_provider: str | None = None,
        prompt_version: str | None = None,
        execution_id: uuid.UUID | None = None,
        actor_type: AuditActorType = AuditActorType.AGENT,
        parent_ids: list[uuid.UUID] | None = None,
    ) -> Artefact:
        """Create the next version of an existing artefact lineage.

        The new row inherits ``workflow_id``, ``type``, and ``parent_ids``
        from the latest existing version, unless ``parent_ids`` is given: a
        version may be derived from a different parent than the last one (a
        CI result validating the next engineering iteration's code), and then
        carries exactly those parents (validated like on ``create``). Earlier
        versions are never touched. Version numbers are assigned as
        ``MAX(version) + 1`` for the lineage inside this transaction, and
        the ``(artefact_id, version)`` unique constraint
        (``uq_artefact_version``) is the final safety net against a
        concurrent writer picking the same number.
        """
        previous = self.get_latest_version(artefact_id)
        new_version = previous.version + 1
        content = scrub_obj(content)  # no token-shaped string is ever stored
        if parent_ids is None:
            new_parent_ids = previous.parent_ids
        else:
            validated = self._require_parents(parent_ids, previous.workflow_id)
            new_parent_ids = [str(pid) for pid in validated] or None

        new_row = Artefact(
            artefact_id=previous.artefact_id,
            workflow_id=previous.workflow_id,
            type=previous.type,
            version=new_version,
            content=content,
            status=status,
            parent_ids=new_parent_ids,
            produced_by=produced_by,
            model_provider=model_provider,
            prompt_version=prompt_version,
            execution_id=execution_id,
            content_hash=calculate_content_hash(content),
        )
        self._db.add(new_row)
        self._db.flush()

        self._audit.record(
            workflow_id=previous.workflow_id,
            event_type=AuditEventType.ARTEFACT_VERSION_CREATED,
            actor_type=actor_type,
            actor_id=produced_by,
            metadata={
                "artefact_id": str(previous.artefact_id),
                "version": new_version,
                "previous_version": previous.version,
            },
        )
        return new_row

    # -- retrieval -----------------------------------------------------------

    def get(self, id: uuid.UUID) -> Artefact:
        """Get a single artefact row by its row id (``Artefact.id``, not the lineage id)."""
        artefact = self._db.get(Artefact, id)
        if artefact is None:
            raise ArtefactNotFoundError(id)
        return artefact

    def get_version(self, artefact_id: uuid.UUID, version: int) -> Artefact:
        """Get a specific version of an artefact lineage."""
        artefact = self._db.scalars(
            select(Artefact).where(Artefact.artefact_id == artefact_id, Artefact.version == version)
        ).first()
        if artefact is None:
            raise ArtefactNotFoundError(artefact_id, version)
        return artefact

    def get_latest_version(self, artefact_id: uuid.UUID) -> Artefact:
        """Get the highest-versioned row in an artefact lineage."""
        artefact = self._db.scalars(
            select(Artefact)
            .where(Artefact.artefact_id == artefact_id)
            .order_by(Artefact.version.desc())
            .limit(1)
        ).first()
        if artefact is None:
            raise ArtefactNotFoundError(artefact_id)
        return artefact

    def get_history(self, artefact_id: uuid.UUID) -> list[Artefact]:
        """Get every version of an artefact lineage, oldest first."""
        return list(
            self._db.scalars(
                select(Artefact)
                .where(Artefact.artefact_id == artefact_id)
                .order_by(Artefact.version)
            )
        )

    def get_for_workflow(self, workflow_id: uuid.UUID) -> list[Artefact]:
        """Get every artefact row (all lineages, all versions) belonging to a workflow."""
        return list(
            self._db.scalars(
                select(Artefact)
                .where(Artefact.workflow_id == workflow_id)
                .order_by(Artefact.created_at)
            )
        )

    def get_children(self, artefact_id: uuid.UUID) -> list[Artefact]:
        """Get artefacts that list ``artefact_id`` among their ``parent_ids``.

        Matches on the lineage id, not the child's own row id, so a child
        created against any parent version is found regardless of which
        version of the child is queried.
        """
        str_id = str(artefact_id)
        candidates = self._db.scalars(select(Artefact).where(Artefact.parent_ids.isnot(None)))
        return [a for a in candidates if a.parent_ids and str_id in a.parent_ids]

    def get_parents(self, artefact_id: uuid.UUID) -> list[Artefact]:
        """Get the latest version of each artefact listed in this artefact's ``parent_ids``."""
        artefact = self.get_latest_version(artefact_id)
        if not artefact.parent_ids:
            return []
        return [self.get_latest_version(uuid.UUID(pid)) for pid in artefact.parent_ids]

    # -- relationships -------------------------------------------------------

    def link_parent(self, child_artefact: Artefact, parent_artefact: Artefact) -> Artefact:
        """Add ``parent_artefact`` to ``child_artefact.parent_ids`` if not already present.

        Preserves any existing parent ids (additive, never overwrites).
        Rejects a self-reference and a parent from a different workflow.
        Idempotent: linking the same parent twice is a no-op, not an error.
        """
        if child_artefact.artefact_id == parent_artefact.artefact_id:
            raise InvalidParentArtefactError(
                "An artefact cannot be its own parent",
                artefact_id=child_artefact.artefact_id,
                parent_id=parent_artefact.artefact_id,
            )
        if child_artefact.workflow_id != parent_artefact.workflow_id:
            raise InvalidParentArtefactError(
                "Parent artefact must belong to the same workflow as the child",
                artefact_id=child_artefact.artefact_id,
                parent_id=parent_artefact.artefact_id,
            )

        existing = list(child_artefact.parent_ids or [])
        parent_id_str = str(parent_artefact.artefact_id)
        if parent_id_str not in existing:
            existing.append(parent_id_str)
            child_artefact.parent_ids = existing
            self._db.add(child_artefact)
            self._db.flush()

            self._audit.record(
                workflow_id=child_artefact.workflow_id,
                event_type=AuditEventType.ARTEFACT_LINKED,
                actor_type=AuditActorType.SYSTEM,
                metadata={
                    "artefact_id": str(child_artefact.artefact_id),
                    "parent_artefact_id": parent_id_str,
                },
            )
        return child_artefact

    # -- internal helpers ------------------------------------------------------

    def _require_workflow(self, workflow_id: uuid.UUID) -> Workflow:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise WorkflowNotFoundError(workflow_id)
        return workflow

    def _require_parents(
        self, parent_ids: list[uuid.UUID] | None, workflow_id: uuid.UUID
    ) -> list[uuid.UUID]:
        """Validate that each parent id exists and belongs to ``workflow_id``.

        Used only during initial creation (``create``), where the child's
        own artefact id doesn't exist yet, so self-reference cannot occur
        here — ``link_parent`` covers self-reference rejection for the
        post-creation linking path.
        """
        if not parent_ids:
            return []

        validated: list[uuid.UUID] = []
        for parent_id in parent_ids:
            parent = self.get_latest_version(parent_id)
            if parent.workflow_id != workflow_id:
                raise InvalidParentArtefactError(
                    "Parent artefact must belong to the same workflow as the child",
                    artefact_id=parent_id,
                    parent_id=parent_id,
                )
            validated.append(parent_id)
        return validated

    @staticmethod
    def calculate_hash(content: dict[str, Any]) -> str:
        """Public accessor for the same hashing routine used internally by ``create``."""
        return calculate_content_hash(content)
