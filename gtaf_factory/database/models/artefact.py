"""Artefact ORM model.

Persists every versioned output produced along the traceability chain
(Research -> Opportunity -> Epic -> User Story -> Acceptance Criteria ->
Design -> Engineering Task/Run -> Code Execution Result -> CI Result ->
Review Report -> Merge Request, per docs/architecture.md §7). A new version
is always inserted as a new row — existing rows are never overwritten, so
the full conceptual history of an artefact is preserved. See
`orchestrator/artefacts/README.md` for the versioning/lineage design and
`gtaf_factory.orchestrator.artefacts.ArtefactService` for the application-level entry
point — business logic (version numbering, hashing, parent validation)
lives there, not on this model.

`parent_ids` is a JSONB array of parent `artefact_id`s rather than a join
table: lineage queries are simple and the volume is small.

`execution_id` optionally links an artefact to the `AgentExecution` that
produced it, complementing `AgentExecution.
output_artefact_ids` which links in the other direction.
"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Enum, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gtaf_factory.database.session import Base

if TYPE_CHECKING:
    from gtaf_factory.database.models.workflow import Workflow


class ArtefactType(enum.StrEnum):
    """Kind of artefact in the traceability chain.

    The traceability chain:
    Research -> Opportunity -> Epic -> User Story -> Acceptance Criteria ->
    Design -> Engineering Task -> Code Execution Result -> CI Result ->
    Review Report -> Merge Request. ``REVIEW`` is renamed to
    ``REVIEW_REPORT`` to match the SRS's naming exactly; it was not yet
    referenced by any test or other module, so the rename is safe.
    """

    RESEARCH = "RESEARCH"
    PRODUCT_OPPORTUNITY = "PRODUCT_OPPORTUNITY"
    EPIC = "EPIC"
    USER_STORY = "USER_STORY"
    ACCEPTANCE_CRITERIA = "ACCEPTANCE_CRITERIA"
    DESIGN = "DESIGN"
    ENGINEERING_TASK = "ENGINEERING_TASK"
    ENGINEERING_RUN = "ENGINEERING_RUN"
    CODE_EXECUTION_RESULT = "CODE_EXECUTION_RESULT"
    CI_RESULT = "CI_RESULT"
    REVIEW_REPORT = "REVIEW_REPORT"
    MERGE_REQUEST = "MERGE_REQUEST"
    ESCALATION_REPORT = "ESCALATION_REPORT"
    HUMAN_FEEDBACK = "HUMAN_FEEDBACK"
    # The unresolved review threads of the Draft MR for one revision round.
    MR_REVIEW_FEEDBACK = "MR_REVIEW_FEEDBACK"
    EVALUATION_REPORT = "EVALUATION_REPORT"
    IMPROVEMENT_PROPOSAL = "IMPROVEMENT_PROPOSAL"
    SELF_IMPROVEMENT_RUN = "SELF_IMPROVEMENT_RUN"


class ArtefactStatus(enum.StrEnum):
    """Lifecycle status of a single artefact version."""

    DRAFT = "DRAFT"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class Artefact(Base):
    __tablename__ = "artefacts"
    __table_args__ = (
        # An artefact version must be unambiguous within its own lineage.
        # Assumption: "artefact_id" identifies a lineage (a logical
        # artefact across versions), so (artefact_id, version) is the
        # natural uniqueness key. Revisit this if a join-table lineage model
        # replaces the JSONB parent_ids approach.
        UniqueConstraint("artefact_id", "version", name="uq_artefact_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    artefact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=uuid.uuid4, index=True
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, index=True
    )
    type: Mapped[ArtefactType] = mapped_column(
        Enum(ArtefactType, name="artefact_type"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[ArtefactStatus] = mapped_column(
        Enum(ArtefactStatus, name="artefact_status"),
        nullable=False,
        default=ArtefactStatus.DRAFT,
    )
    parent_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    produced_by: Mapped[str] = mapped_column(String(255), nullable=False)
    model_provider: Mapped[str | None] = mapped_column(String(255), nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    execution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_executions.execution_id"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    workflow: Mapped["Workflow"] = relationship(back_populates="artefacts")
