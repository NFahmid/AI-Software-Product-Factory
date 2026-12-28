"""Checkpoint ORM model.

Persists a durable snapshot of a workflow's state at a meaningful point in
the pipeline, so an interrupted workflow can resume from its last valid
point instead of restarting from ``NEW``.

This is a plain application-level table, distinct from — and not to be
confused with — LangGraph's own checkpointer (in memory; see
``docs/architecture.md``, "Graph checkpointer"). ``Checkpoint`` only needs to answer "what was the last known-good
workflow state, and what artefacts existed at that point" — it does not
attempt to serialize an in-flight LangGraph execution graph.

Checkpoints are additive, like ``Artefact`` versions and ``AuditEvent``
rows: a new checkpoint is always a new row. A failed attempt is recorded
as its own row with ``status=FAILED`` rather than overwriting the last
valid checkpoint, so "a failed operation must not overwrite the last
known valid checkpoint" holds by construction —
resume logic simply queries for the latest row with
``status=VALID``, never the latest row unconditionally.
"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Enum, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.database.session import Base

if TYPE_CHECKING:
    from gtaf_factory.database.models.workflow import Workflow


class CheckpointStatus(enum.StrEnum):
    """Whether a checkpoint represents a valid resumable point or a failed attempt."""

    VALID = "VALID"
    FAILED = "FAILED"


class Checkpoint(Base):
    __tablename__ = "checkpoints"

    checkpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, index=True
    )
    state: Mapped[WorkflowState] = mapped_column(
        Enum(WorkflowState, name="workflow_state"), nullable=False, index=True
    )
    status: Mapped[CheckpointStatus] = mapped_column(
        Enum(CheckpointStatus, name="checkpoint_status"),
        nullable=False,
        default=CheckpointStatus.VALID,
        index=True,
    )
    # References to persisted Artefact rows (Artefact.id values) that were
    # current as of this checkpoint — deliberately references, not copies,
    # so a checkpoint stores references to persisted artefacts rather than
    # duplicating their contents.
    artefact_refs: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # Small orchestrator configuration/context (e.g. which node to resume
    # at). Intentionally NOT a place for full agent output — that belongs
    # in Artefact.content. Kept small per "do not store arbitrary huge
    # objects unnecessarily."
    orchestrator_context: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    iteration_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    workflow: Mapped["Workflow"] = relationship(back_populates="checkpoints")
