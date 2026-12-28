"""Record what a person found after the factory delivered a change (``factory feedback``).

The feedback is a ``HUMAN_FEEDBACK`` artefact whose parent is the workflow's latest merge
request (or, without one, its latest review or engineering run), so it sits in the traceability
chain next to what it judges. Each call adds a new lineage: feedback is never edited. Does not
commit; the caller owns the transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext
from gtaf_factory.schemas.human_feedback import HUMAN_FEEDBACK_SCHEMA

PRODUCED_BY = "human_feedback"
_PARENT_ORDER = (
    ArtefactType.MERGE_REQUEST,
    ArtefactType.REVIEW_REPORT,
    ArtefactType.ENGINEERING_RUN,
)


class FeedbackError(ValueError):
    """The feedback cannot be stored (no delivered change, or invalid content)."""


def _latest(rows: Sequence[Artefact], kind: ArtefactType) -> Artefact | None:
    mine = [a for a in rows if a.type is kind]
    return max(mine, key=lambda a: (a.created_at, a.version)) if mine else None


def record_feedback(
    db: Session,
    workflow_id: uuid.UUID,
    *,
    actor: str,
    verdict: str,
    defects: Sequence[dict[str, Any]] = (),
    note: str = "",
    score: int | None = None,
    actor_type: AuditActorType = AuditActorType.HUMAN,
) -> Artefact:
    artefacts = ArtefactService(db)
    rows = artefacts.get_for_workflow(workflow_id)
    parent = next((p for k in _PARENT_ORDER if (p := _latest(rows, k)) is not None), None)
    if parent is None:
        raise FeedbackError("the workflow has no engineering run, review or merge request yet")
    mr = _latest(rows, ArtefactType.MERGE_REQUEST)
    review = _latest(rows, ArtefactType.REVIEW_REPORT)
    content: dict[str, Any] = {
        "schema_version": HUMAN_FEEDBACK_SCHEMA,
        "workflow_id": str(workflow_id),
        "actor": actor,
        "verdict": verdict,
        "score": score,
        "defects": [dict(d) for d in defects],
        "note": note,
        "source_merge_request_id": str(mr.artefact_id) if mr is not None else None,
        "source_review_id": str(review.artefact_id) if review is not None else None,
    }
    result = ArtefactValidator().validate(
        ArtefactType.HUMAN_FEEDBACK, content, ValidationContext(artefact_repository=artefacts)
    )
    if not result.valid:
        raise FeedbackError(
            "; ".join(f"{e.path}: {e.message}" for e in result.errors[:5]) or "invalid feedback"
        )
    return artefacts.create(
        workflow_id=workflow_id,
        type=ArtefactType.HUMAN_FEEDBACK,
        content=content,
        produced_by=PRODUCED_BY,
        status=ArtefactStatus.APPROVED,
        parent_ids=[parent.artefact_id],
        actor_type=actor_type,
    )
