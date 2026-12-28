"""Approval ORM model.

Records a human decision at one of the two mandatory approval gates
(product approval, final MR review — see docs/architecture.md §4). Always
captures human identity, timestamp, decision, and optional comment.
"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Enum, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gtaf_factory.database.session import Base

if TYPE_CHECKING:
    from gtaf_factory.database.models.workflow import Workflow


class ApprovalType(enum.StrEnum):
    PRODUCT_APPROVAL = "PRODUCT_APPROVAL"
    FINAL_MR_REVIEW = "FINAL_MR_REVIEW"
    # A human's decision on a workflow waiting in
    # HUMAN_INTERVENTION_REQUIRED (APPROVED = grant more iterations, CANCELLED = cancel,
    # REJECTED = mark failed).
    INTERVENTION_RESOLUTION = "INTERVENTION_RESOLUTION"
    # A human's decision on the Design Agent's output, at the optional design gate the CLI offers
    # (APPROVED = continue to implementation, REVISION_REQUESTED = the design is generated again
    # with the comment, REJECTED = the workflow ends as CANCELLED).
    DESIGN_APPROVAL = "DESIGN_APPROVAL"
    # A human asked the factory to address the review comments on the open Draft MR
    # (AWAITING_HUMAN_REVIEW -> CHANGES_REQUIRED); one approval per revision round.
    MR_REVISION_REQUEST = "MR_REVISION_REQUEST"
    # A human approved building the next round on commits a person pushed to the factory's branch.
    MR_COMMIT_ADOPTION = "MR_COMMIT_ADOPTION"
    # A human's decision on a risky change set (AWAITING_CHANGE_APPROVAL): APPROVED = run CI on it,
    # REJECTED = send it back with the comment, CANCELLED = cancel the workflow. Bound to the commit.
    CHANGE_SET_APPROVAL = "CHANGE_SET_APPROVAL"
    # A human added money on top of the workflow's cost cap (APPROVED; the amount is in the comment
    # metadata and in ``Workflow.cost_cap_granted_usd``).
    COST_GRANT = "COST_GRANT"


class ApprovalDecision(enum.StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REVISION_REQUESTED = "REVISION_REQUESTED"
    CANCELLED = "CANCELLED"


class Approval(Base):
    __tablename__ = "approvals"

    approval_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, index=True
    )
    approval_type: Mapped[ApprovalType] = mapped_column(
        Enum(ApprovalType, name="approval_type"), nullable=False
    )
    decision: Mapped[ApprovalDecision] = mapped_column(
        Enum(ApprovalDecision, name="approval_decision"), nullable=False
    )
    approved_by: Mapped[str] = mapped_column(String(255), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    workflow: Mapped["Workflow"] = relationship(back_populates="approvals")
