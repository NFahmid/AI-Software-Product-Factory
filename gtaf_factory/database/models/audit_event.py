"""AuditEvent ORM model.

Append-only audit trail (rows are
inserted only, never updated or deleted). `metadata` is JSONB so each
event type can carry whatever structured detail it needs without a schema
migration per event kind.
"""

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import BigInteger, Enum, ForeignKey, Identity, String, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gtaf_factory.database.session import Base

if TYPE_CHECKING:
    from gtaf_factory.database.models.workflow import Workflow


class AuditEventType(enum.StrEnum):
    """Known audit event kinds.

    Extensible by design (new members can be added in a future migration).
    The original coarse set (workflow creation, state transition, agent execution,
    tool invocation, human approval/rejection, code generation, test
    execution, review decision, branch creation, MR creation, failure,
    retry) is kept for backward compatibility. The finer-grained members
    emitted by ``AuditService``/``ArtefactService``/the state machine's audit
    hook are ``ARTEFACT_CREATED``, ``ARTEFACT_VERSION_CREATED``,
    ``STATE_TRANSITIONED``, the split ``AGENT_EXECUTION_*`` lifecycle
    events, and renamed-for-clarity variants of the original event/action
    pairs. Original members without a finer-grained equivalent are retained
    unused rather than removed, since removing an enum member is a
    breaking schema change. The checkpoint/resume API layer records
    ``CHECKPOINT_CREATED`` and ``WORKFLOW_RESUMED``. The product-approval
    gate's revision and cancellation actions record
    ``HUMAN_REVISION_REQUESTED`` and ``WORKFLOW_CANCELLED``
    (``HUMAN_APPROVAL``/``HUMAN_REJECTION`` cover approve/reject).
    The validation engine records ``VALIDATION_STARTED``, ``VALIDATION_CHECK_COMPLETED`` and
    ``VALIDATION_COMPLETED`` (a failed validation uses ``FAILURE``), and
    ``CI_GATE_EVALUATED`` is the CI gate's decision for one iteration.
    The Reviewer Agent records ``REVIEW_STARTED`` and ``REVIEW_FAILED``
    (a finished review uses ``REVIEW_COMPLETED``), and
    ``REVIEW_INDEPENDENCE_VIOLATION`` for a review refused by the Reviewer independence policy.
    The correction loop records ``LOOP_LIMIT_REACHED`` (its iteration limit stopped a
    run), ``ESCALATION_ENTERED`` (a workflow moved to HUMAN_INTERVENTION_REQUIRED, with its
    category and escalation report), ``INTERVENTION_RESOLVED`` (a human decided it) and
    ``ITERATIONS_GRANTED`` (that decision granted extra engineering runs).
    The repo profile step (before the PM Agent) adds ``REPO_PROFILE_GENERATED`` (a new profile was
    built for a commit SHA), ``REPO_PROFILE_REUSED`` (the cached profile for that SHA was used),
    ``REPO_PROFILE_SKIPPED`` (profiling is off or not configured) and ``REPO_PROFILE_FAILED``
    (it was attempted and failed), ``REPO_PROFILE_PINNED`` (the profile every agent of the
    workflow is given was fixed). Onboarding a repository without a hand-written CI check list
    adds ``VALIDATION_CONFIG_DRAFTED`` and, once a person decides it, ``VALIDATION_CONFIG_DECIDED``.
    Local copies (``gtaf_factory.orchestrator.local_copies``) add ``LOCAL_COPY_SYNCED`` (an engineering
    iteration was fetched into the workflow's local copy), ``LOCAL_VERSION_SAVED``,
    ``LOCAL_VERSION_DISCARDED`` (a person decided the workflow's version) and
    ``LOCAL_VERSION_DELETED`` (a saved version was removed, or its local copy was). They are always
    recorded against the workflow whose version they concern.
    """

    WORKFLOW_CREATED = "WORKFLOW_CREATED"
    STATE_TRANSITION = "STATE_TRANSITION"
    STATE_TRANSITIONED = "STATE_TRANSITIONED"
    ARTEFACT_CREATED = "ARTEFACT_CREATED"
    ARTEFACT_VERSION_CREATED = "ARTEFACT_VERSION_CREATED"
    ARTEFACT_LINKED = "ARTEFACT_LINKED"
    AGENT_EXECUTION = "AGENT_EXECUTION"
    AGENT_EXECUTION_STARTED = "AGENT_EXECUTION_STARTED"
    AGENT_EXECUTION_COMPLETED = "AGENT_EXECUTION_COMPLETED"
    AGENT_EXECUTION_FAILED = "AGENT_EXECUTION_FAILED"
    TOOL_INVOCATION = "TOOL_INVOCATION"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    HUMAN_REJECTION = "HUMAN_REJECTION"
    HUMAN_REVISION_REQUESTED = "HUMAN_REVISION_REQUESTED"
    WORKFLOW_CANCELLED = "WORKFLOW_CANCELLED"
    CODE_GENERATION = "CODE_GENERATION"
    CODE_GENERATED = "CODE_GENERATED"
    TEST_EXECUTION = "TEST_EXECUTION"
    TEST_EXECUTED = "TEST_EXECUTED"
    REVIEW_DECISION = "REVIEW_DECISION"
    REVIEW_COMPLETED = "REVIEW_COMPLETED"
    BRANCH_CREATION = "BRANCH_CREATION"
    BRANCH_CREATED = "BRANCH_CREATED"
    MR_CREATION = "MR_CREATION"
    MR_CREATED = "MR_CREATED"
    FAILURE = "FAILURE"
    RETRY = "RETRY"
    CHECKPOINT_CREATED = "CHECKPOINT_CREATED"
    WORKFLOW_RESUMED = "WORKFLOW_RESUMED"
    VALIDATION_STARTED = "VALIDATION_STARTED"
    VALIDATION_CHECK_COMPLETED = "VALIDATION_CHECK_COMPLETED"
    VALIDATION_COMPLETED = "VALIDATION_COMPLETED"
    CI_GATE_EVALUATED = "CI_GATE_EVALUATED"
    REVIEW_STARTED = "REVIEW_STARTED"
    REVIEW_FAILED = "REVIEW_FAILED"
    REVIEW_INDEPENDENCE_VIOLATION = "REVIEW_INDEPENDENCE_VIOLATION"
    LOOP_LIMIT_REACHED = "LOOP_LIMIT_REACHED"
    ESCALATION_ENTERED = "ESCALATION_ENTERED"
    INTERVENTION_RESOLVED = "INTERVENTION_RESOLVED"
    ITERATIONS_GRANTED = "ITERATIONS_GRANTED"
    REPO_PROFILE_GENERATED = "REPO_PROFILE_GENERATED"
    REPO_PROFILE_REUSED = "REPO_PROFILE_REUSED"
    REPO_PROFILE_SKIPPED = "REPO_PROFILE_SKIPPED"
    REPO_PROFILE_FAILED = "REPO_PROFILE_FAILED"
    REPO_PROFILE_PINNED = "REPO_PROFILE_PINNED"
    VALIDATION_CONFIG_DRAFTED = "VALIDATION_CONFIG_DRAFTED"
    VALIDATION_CONFIG_DECIDED = "VALIDATION_CONFIG_DECIDED"
    VALIDATION_CONFIG_VERIFIED = "VALIDATION_CONFIG_VERIFIED"
    LOCAL_COPY_SYNCED = "LOCAL_COPY_SYNCED"
    LOCAL_VERSION_SAVED = "LOCAL_VERSION_SAVED"
    LOCAL_VERSION_DISCARDED = "LOCAL_VERSION_DISCARDED"
    LOCAL_VERSION_DELETED = "LOCAL_VERSION_DELETED"
    MR_OUTCOME_RECORDED = "MR_OUTCOME_RECORDED"
    MR_REVISION_REQUESTED = "MR_REVISION_REQUESTED"
    MR_EXTERNAL_COMMIT_ADOPTED = "MR_EXTERNAL_COMMIT_ADOPTED"
    # Red-team fixes (2026-12): a pushed change set needs a person (``engineering.risky_changes``),
    # and the person's decision; a workflow reached its cost cap, and a person added money.
    RISKY_CHANGE_FLAGGED = "RISKY_CHANGE_FLAGGED"
    CHANGE_SET_DECIDED = "CHANGE_SET_DECIDED"
    COST_CAP_REACHED = "COST_CAP_REACHED"
    COST_GRANTED = "COST_GRANTED"
    #: Full automation decided a question a person would have answered (gate, decision, on whose
    #: behalf, evidence; ``gtaf_factory.automation.decider``).
    AUTOMATIC_DECISION = "AUTOMATIC_DECISION"


class AuditActorType(enum.StrEnum):
    HUMAN = "HUMAN"
    AGENT = "AGENT"
    SYSTEM = "SYSTEM"


class AuditEvent(Base):
    __tablename__ = "audit_events"

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # Monotonic insertion-order tiebreaker. `timestamp` alone is NOT
    # sufficient to order events reliably: PostgreSQL's `now()` returns
    # the same value for every statement inside one transaction (it's
    # transaction-start time), and several audit events are routinely
    # written in a single transaction (e.g. WorkflowService.create_workflow
    # writes WORKFLOW_CREATED, ARTEFACT_CREATED, and CHECKPOINT_CREATED
    # together) — `event_id` (a random UUID) is no help either, since it
    # doesn't correlate with insertion order. A DB-generated identity
    # column guarantees strictly increasing values in true insertion
    # order regardless of transaction timing.
    sequence: Mapped[int] = mapped_column(
        BigInteger, Identity(always=True), nullable=False, unique=True, index=True
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, index=True
    )
    event_type: Mapped[AuditEventType] = mapped_column(
        Enum(AuditEventType, name="audit_event_type"), nullable=False, index=True
    )
    actor_type: Mapped[AuditActorType] = mapped_column(
        Enum(AuditActorType, name="audit_actor_type"), nullable=False
    )
    actor_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    event_metadata: Mapped[dict[str, Any] | None] = mapped_column("metadata", JSONB, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    workflow: Mapped["Workflow"] = relationship(back_populates="audit_events")
