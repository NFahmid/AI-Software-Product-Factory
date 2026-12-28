"""AgentExecution ORM model.

Records a single agent invocation (PM, Design, Engineering, Reviewer, ...)
for reproducibility and cost analysis. `input_artefact_ids` /
`output_artefact_ids` use JSONB arrays of artefact ids rather than join
tables, consistent with the `parent_ids` approach on Artefact.
"""

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Enum, ForeignKey, Integer, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gtaf_factory.database.session import Base

if TYPE_CHECKING:
    from gtaf_factory.database.models.workflow import Workflow


class AgentExecutionStatus(enum.StrEnum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class AgentExecution(Base):
    __tablename__ = "agent_executions"

    execution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, index=True
    )
    agent_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    input_artefact_ids: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    output_artefact_ids: Mapped[list[Any] | None] = mapped_column(JSONB, nullable=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[AgentExecutionStatus] = mapped_column(
        Enum(AgentExecutionStatus, name="agent_execution_status"),
        nullable=False,
        default=AgentExecutionStatus.RUNNING,
        index=True,
    )
    started_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Retried attempts of this execution's work (transient failures). Not correction
    # iterations: ``Workflow.iteration_count`` is a separate counter.
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Structured facts about this execution that have no column of their own. The Reviewer
    # records its independence from the Engineering run here; None for the rest.
    run_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    workflow: Mapped["Workflow"] = relationship(back_populates="agent_executions")
