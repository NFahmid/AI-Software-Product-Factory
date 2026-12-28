"""Workflow ORM model.

Represents a single run of the product-factory pipeline (Problem Statement
through Human Review). This model stores `current_state` only; transition
validation is the state machine's job (``orchestrator.state_machine``).
"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Enum, Float, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gtaf_factory.database.session import Base

if TYPE_CHECKING:
    from gtaf_factory.database.models.agent_execution import AgentExecution
    from gtaf_factory.database.models.approval import Approval
    from gtaf_factory.database.models.artefact import Artefact
    from gtaf_factory.database.models.audit_event import AuditEvent
    from gtaf_factory.database.models.checkpoint import Checkpoint


class WorkflowStatus(enum.StrEnum):
    """Coarse lifecycle status of a workflow run."""

    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class WorkflowState(enum.StrEnum):
    """Fine-grained pipeline state.

    Transition rules are enforced by ``orchestrator.state_machine``; this
    model does not validate transitions.
    """

    NEW = "NEW"
    PM_RUNNING = "PM_RUNNING"
    AWAITING_PRODUCT_APPROVAL = "AWAITING_PRODUCT_APPROVAL"
    PRODUCT_REJECTED = "PRODUCT_REJECTED"
    APPROVED_FOR_DESIGN = "APPROVED_FOR_DESIGN"
    DESIGN_RUNNING = "DESIGN_RUNNING"
    DESIGN_COMPLETE = "DESIGN_COMPLETE"
    READY_FOR_IMPLEMENTATION = "READY_FOR_IMPLEMENTATION"
    ENGINEERING_RUNNING = "ENGINEERING_RUNNING"
    CI_RUNNING = "CI_RUNNING"
    REVIEW_RUNNING = "REVIEW_RUNNING"
    CHANGES_REQUIRED = "CHANGES_REQUIRED"
    REVIEW_PASSED = "REVIEW_PASSED"
    DRAFT_MR_CREATED = "DRAFT_MR_CREATED"
    AWAITING_HUMAN_REVIEW = "AWAITING_HUMAN_REVIEW"
    # The engineering run pushed a risky change set (deleted tests or many files, install scripts,
    # new dependencies; ``engineering.risky_changes``). CI has not run; a person approves (-> CI_RUNNING),
    # rejects (-> CHANGES_REQUIRED, with the comment as feedback) or cancels.
    AWAITING_CHANGE_APPROVAL = "AWAITING_CHANGE_APPROVAL"
    # The correction loop reached its limit, or the Reviewer asked for a human.
    # Not terminal, and left only through a human's resolution (see
    # ``gtaf_factory.orchestrator.state_machine.intervention``).
    HUMAN_INTERVENTION_REQUIRED = "HUMAN_INTERVENTION_REQUIRED"
    # The Draft MR's outcome on GitLab, recorded by ``MrLifecycleService.sync`` (terminal): a person
    # merged it, or closed it without merging.
    MR_MERGED = "MR_MERGED"
    MR_CLOSED = "MR_CLOSED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class Workflow(Base):
    __tablename__ = "workflows"

    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[WorkflowStatus] = mapped_column(
        Enum(WorkflowStatus, name="workflow_status"),
        nullable=False,
        default=WorkflowStatus.ACTIVE,
    )
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    current_state: Mapped[WorkflowState] = mapped_column(
        Enum(WorkflowState, name="workflow_state"),
        nullable=False,
        default=WorkflowState.NEW,
        index=True,
    )
    # How many times the workflow was sent back to CHANGES_REQUIRED (by CI or by a review): the
    # number of engineering runs so far, minus the first. Written in exactly one place, the state
    # machine, when it accepts a transition into CHANGES_REQUIRED from CI_RUNNING or
    # REVIEW_RUNNING (``gtaf_factory.orchestrator.state_machine.machine``). Never reset.
    iteration_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Extra engineering runs a human granted on top of the policy's ``max_engineering_iterations``.
    # The allowed number of runs for this workflow is the policy value plus this.
    granted_iterations: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Dollars a human added on top of ``WORKFLOW_COST_CAP_USD`` for this workflow (cost grants).
    cost_cap_granted_usd: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    # The repository this workflow works on: a ``RepoConnection`` chosen in the CLI, or NULL for
    # the ``.env`` default. Set once at creation; a workflow never moves to another repository.
    repo_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "repo_connections.connection_id",
            name="fk_workflows_repo_connection_id_repo_connections",
        ),
        nullable=True,
    )
    # The repository profile every agent of this workflow is given, pinned at onboarding so PM,
    # Design, Engineer and Reviewer all see the same snapshot (``gtaf_factory.orchestrator.repo_profile``).
    repo_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        # use_alter: repo_profiles also points back at workflows (created_by_workflow_id), so
        # this side of the cycle is created after both tables.
        ForeignKey(
            "repo_profiles.profile_id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_workflows_repo_profile_id_repo_profiles",
        ),
        nullable=True,
    )

    artefacts: Mapped[list["Artefact"]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    agent_executions: Mapped[list["AgentExecution"]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    approvals: Mapped[list["Approval"]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    audit_events: Mapped[list["AuditEvent"]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
    checkpoints: Mapped[list["Checkpoint"]] = relationship(
        back_populates="workflow", cascade="all, delete-orphan"
    )
