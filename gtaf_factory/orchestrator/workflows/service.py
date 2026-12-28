"""Application-level workflow control service.

``WorkflowService`` is the single application-layer entry point the API
routes (``api/routes/workflows.py``) call into. It is the "Service /
Application Layer" in this layering:

    FastAPI
        v
    Service / Application Layer   <-- this module
        v
    Repository + State Machine
        v
    Orchestrator
        v
    Database / Artefact Store / Audit

It owns nothing at the HTTP level (no status codes, no request/response
schemas) and does not itself decide transaction boundaries beyond what it
needs internally — every public method here performs one complete,
coherent unit of work (create a workflow + its initial artefact + its
audit event + its checkpoint; or approve + transition + checkpoint) using
a single ``Session``, and leaves the final ``db.commit()`` to the caller
(the API route), consistent with every other persistence service.

This module never mutates ``Workflow.current_state`` directly — every
state change goes through ``WorkflowStateMachine.transition()``,
which is also where the ``STATE_TRANSITIONED`` audit event and any other
transition listeners fire from (see ``gtaf_factory.orchestrator.state_machine.audit``).
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.common.attachments import RequestAttachments
from gtaf_factory.agents.design.input import DesignRevisionContext
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditActorType, AuditEvent, AuditEventType
from gtaf_factory.database.models.checkpoint import Checkpoint, CheckpointStatus
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.factory_common.logging_setup import in_stage
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment
from gtaf_factory.orchestrator.attachments.service import AttachmentService, request_attachments
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.checkpoints.service import CheckpointService
from gtaf_factory.orchestrator.costs import CostSummaryService, WorkflowCost
from gtaf_factory.orchestrator.default_policy import default_policy
from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.intervention import (
    RESOLUTION_TARGET,
    allowed_iterations,
)
from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine
from gtaf_factory.orchestrator.workflows.exceptions import (
    InvalidWorkflowOperationError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.workflows.intervention import (
    DEFAULT_GRANTED_ITERATIONS,
    HUMAN_ACTOR_TYPE,
    InterventionDecision,
    InterventionNotAllowedError,
    InvalidInterventionError,
    is_human_actor_id,
)
from gtaf_factory.policy_engine import PolicyEngine


def _audit_actor_type(actor: str | None) -> AuditActorType:
    """``SYSTEM`` for an approval full automation gave on a person's behalf (its actor id starts
    with ``automation:``, see ``gtaf_factory.automation.authority``), else ``HUMAN``."""
    return (
        AuditActorType.SYSTEM
        if (actor or "").strip().lower().startswith("automation:")
        else AuditActorType.HUMAN
    )


# Workflow states from which a resume attempt is meaningful. A resume must never
# "blindly restart" a workflow that is already
# in a terminal state (FAILED, CANCELLED, DRAFT_MR_CREATED,
# AWAITING_HUMAN_REVIEW, PRODUCT_REJECTED — every state with no outgoing
# transitions in orchestrator.state_machine.transitions.ALLOWED_TRANSITIONS).
_TERMINAL_STATES = frozenset(
    {
        WorkflowState.FAILED,
        WorkflowState.CANCELLED,
        WorkflowState.DRAFT_MR_CREATED,
        WorkflowState.AWAITING_HUMAN_REVIEW,
        WorkflowState.PRODUCT_REJECTED,
        WorkflowState.MR_MERGED,
        WorkflowState.MR_CLOSED,
    }
)


@dataclass
class PMRunContext:
    """Everything the PM orchestration layer needs to run for a workflow.

    Returned by ``WorkflowService.get_pm_run_context`` so the API route
    (and only the API route, which composes ``WorkflowService`` with
    ``gtaf_factory.orchestrator.pm.PMAgentService``) never has to reach into
    ``WorkflowService``'s internals (its ``Session`` or its private
    ``ArtefactService``) to gather this — a first-run vs. revision-run
    decision and its data belong in the service layer, not scattered
    across route code.
    """

    problem_title: str
    problem_description: str
    research_artefact_id: uuid.UUID
    is_revision: bool
    previous_opportunity_content: dict | None = None
    previous_opportunity_artefact_id: uuid.UUID | None = None
    previous_user_story_content: dict | None = None
    previous_user_story_artefact_id: uuid.UUID | None = None
    revision_comment: str | None = None
    #: The files attached to the request; None when there are none.
    attachments: RequestAttachments | None = None


@dataclass
class WorkflowDetail:
    """Everything the API layer needs to render GET /workflows/{id}.

    A plain assembly of already-fetched ORM rows — not a second
    persistence model, just a return-value shape so the route doesn't
    need to know how to gather a workflow's latest checkpoint/artefacts
    itself.
    """

    workflow: Workflow
    latest_checkpoint: Checkpoint | None
    artefact_refs: list[Artefact]
    # Where the workflow is against its engineering-run limit, and the latest
    # escalation report (None until the workflow has been escalated).
    iteration_limit: "IterationLimitView | None" = None
    # What the workflow has cost so far (any state), per agent and per run.
    cost: WorkflowCost | None = None
    escalation_report: Artefact | None = None


@dataclass(frozen=True)
class IterationLimitView:
    """The workflow's position against the correction loop's limit (see
    ``gtaf_factory.orchestrator.state_machine.intervention`` for what the numbers mean)."""

    iteration_count: int  # times the workflow was sent back to CHANGES_REQUIRED
    max_engineering_iterations: int  # the policy's limit
    granted_iterations: int  # extra runs humans granted this workflow
    allowed_iterations: int  # max_engineering_iterations + granted_iterations
    limit_reached: bool  # no further engineering run may start


@dataclass(frozen=True)
class InterventionResult:
    """What a human's resolution did."""

    workflow: Workflow
    approval: Approval
    decision: InterventionDecision
    granted: int | None  # extra runs granted by this decision (grant only)


@dataclass
class DesignRunContext:
    """Everything ``gtaf_factory.orchestrator.design.DesignAgentService.run`` needs for a workflow.

    Mirrors ``PMRunContext``/``get_pm_run_context``: the API layer (and
    the graph's ``run_design`` node) never reach into ``WorkflowService``'s
    internals to find "the current User Story" themselves — that lookup
    (the latest USER_STORY artefact on the workflow) lives here, once.
    """

    user_story_artefact_id: uuid.UUID


class WorkflowService:
    """Create, inspect, approve/reject, and resume workflows."""

    def __init__(self, db: Session) -> None:
        self._db = db
        self._artefacts = ArtefactService(db)
        self._audit = AuditService(db)
        self._checkpoints = CheckpointService(db)

    @property
    def db(self) -> Session:
        """The session this service works in (the graph's cost-cap check reads through it)."""
        return self._db

    def commit(self) -> None:
        """Commit the session's current transaction.

        Every public method on this service performs a complete unit of
        work (create/transition + approval/audit/checkpoint) using
        ``db.flush()`` only, leaving the actual commit to the caller — see
        the module docstring. The API layer (``api/routes/workflows.py``)
        calls this after a service method succeeds, rather than reaching
        into a private session attribute.
        """
        self._db.commit()

    def _make_state_machine(
        self, max_engineering_iterations: int | None = None
    ) -> WorkflowStateMachine:
        # A fresh machine per call, with the audit listener attached, so
        # every transition performed through this service is recorded —
        # see orchestrator.state_machine.audit.make_audit_listener.
        machine = WorkflowStateMachine(max_engineering_iterations=max_engineering_iterations)
        machine.add_listener(make_audit_listener(self._db))
        return machine

    def _require_workflow(self, workflow_id: uuid.UUID) -> Workflow:
        workflow = self._db.get(Workflow, workflow_id)
        if workflow is None:
            raise WorkflowNotFoundError(workflow_id)
        return workflow

    # -- creation ------------------------------------------------------------

    def create_workflow(
        self,
        title: str,
        description: str,
        source: str = "human",
        context: str | None = None,
        created_by: str = "human",
        repo_connection_id: uuid.UUID | None = None,
        attachments: Sequence[PreparedAttachment] = (),
    ) -> Workflow:
        """Create a new workflow, its initial problem-statement artefact, and its
        first checkpoint.

        Does NOT run the workflow — only initializes it at ``NEW``; this endpoint
        must not automatically run the pipeline. Order of operations (all in one flush-only
        transaction; the caller commits):

        1. Create the ``Workflow`` row at ``current_state=NEW``.
        2. Persist the problem statement as a ``RESEARCH`` artefact
           (``ArtefactService.create`` also records ``ARTEFACT_CREATED``).
        3. Record a ``WORKFLOW_CREATED`` audit event.
        4. Create the initial ``NEW`` checkpoint.

        ``repo_connection_id`` binds the workflow to a saved repository connection (the CLI's
        choice); None means the ``.env`` repository. It is never changed afterwards.

        ``attachments`` are the checked files of the request (``orchestrator.attachments``),
        stored in the same transaction and named, never quoted, in the audit event. Raises
        ``AttachmentError`` when the set breaks a limit; the caller then commits nothing.
        """
        workflow = Workflow(
            name=title,
            created_by=created_by,
            current_state=WorkflowState.NEW,
            repo_connection_id=repo_connection_id,
        )
        self._db.add(workflow)
        self._db.flush()

        problem_statement = self._artefacts.create(
            workflow_id=workflow.workflow_id,
            type=ArtefactType.RESEARCH,
            content={
                "title": title,
                "description": description,
                "source": source,
                "context": context,
            },
            produced_by=created_by,
            actor_type=AuditActorType.HUMAN if source == "human" else AuditActorType.SYSTEM,
        )

        metadata: dict[str, object] = {"title": title, "source": source}
        if attachments:
            metadata["attachments"] = [
                {"filename": row.filename, "purpose": row.purpose, "sha256": row.sha256}
                for row in AttachmentService(self._db).add(workflow.workflow_id, attachments)
            ]
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=AuditEventType.WORKFLOW_CREATED,
            actor_type=AuditActorType.HUMAN if source == "human" else AuditActorType.SYSTEM,
            actor_id=created_by,
            metadata=metadata,
        )

        self._checkpoints.create(
            workflow_id=workflow.workflow_id,
            state=WorkflowState.NEW,
            status=CheckpointStatus.VALID,
            artefact_refs=[problem_statement.id],
            iteration_count=workflow.iteration_count,
            actor_type=AuditActorType.SYSTEM,
        )

        return workflow

    # -- retrieval -------------------------------------------------------------

    def get_workflow(
        self, workflow_id: uuid.UUID, *, policy: PolicyEngine | None = None
    ) -> WorkflowDetail:
        """Fetch a workflow plus its latest checkpoint and current artefact refs, its position
        against the iteration limit and its latest escalation report (if it was escalated)."""
        workflow = self._require_workflow(workflow_id)

        checkpoints = self._checkpoints.list_for_workflow(workflow_id)
        latest_checkpoint = checkpoints[-1] if checkpoints else None

        artefacts = self._artefacts.get_for_workflow(workflow_id)

        base = (policy or default_policy()).review_loop().max_engineering_iterations
        allowed = allowed_iterations(workflow, base)
        reports = [a for a in artefacts if a.type == ArtefactType.ESCALATION_REPORT]
        return WorkflowDetail(
            workflow=workflow,
            latest_checkpoint=latest_checkpoint,
            artefact_refs=artefacts,
            iteration_limit=IterationLimitView(
                iteration_count=workflow.iteration_count,
                max_engineering_iterations=base,
                granted_iterations=workflow.granted_iterations,
                allowed_iterations=allowed,
                limit_reached=workflow.iteration_count >= allowed,
            ),
            escalation_report=(
                self._artefacts.get_latest_version(reports[0].artefact_id) if reports else None
            ),
            cost=self.cost_summary(workflow_id),
        )

    def cost_summary(self, workflow_id: uuid.UUID) -> WorkflowCost:
        """What the workflow has cost up to its current stage, per agent and per run."""
        self._require_workflow(workflow_id)
        return CostSummaryService(self._db).for_workflow(workflow_id)

    def get_audit_history(self, workflow_id: uuid.UUID) -> list[AuditEvent]:
        """Return the full chronological audit trail for a workflow."""
        self._require_workflow(workflow_id)
        return self._audit.list_for_workflow(workflow_id)

    def get_pm_run_context(self, workflow_id: uuid.UUID) -> PMRunContext:
        """Gather everything ``gtaf_factory.orchestrator.pm.PMAgentService.run`` needs for this workflow.

        Distinguishes a first PM run from a revision run purely from
        persisted state (the revision path), never from a
        caller-supplied flag: ``PM_RUNNING`` with an existing
        ``PRODUCT_OPPORTUNITY``/``USER_STORY`` artefact already on the
        workflow means a revision was just requested
        (``request_product_revision`` is the only method that produces
        that combination); anything else is treated as a first run.

        For a revision, the revision comment is read back from the most
        recent ``HUMAN_REVISION_REQUESTED`` audit event — the same
        comment ``request_product_revision`` recorded — rather than
        asked for again, so the human only states the requested change
        once.
        """
        workflow = self._require_workflow(workflow_id)
        artefacts = self._artefacts.get_for_workflow(workflow_id)

        research_artefact = next((a for a in artefacts if a.type == ArtefactType.RESEARCH), None)
        if (
            research_artefact is None
        ):  # pragma: no cover - defensive; create_workflow always adds one
            raise InvalidWorkflowOperationError(
                "Workflow has no problem-statement artefact to run the PM Agent against.",
                workflow_id=workflow_id,
            )

        opportunity_ref = next(
            (a for a in artefacts if a.type == ArtefactType.PRODUCT_OPPORTUNITY), None
        )
        story_ref = next((a for a in artefacts if a.type == ArtefactType.USER_STORY), None)

        is_revision = (
            workflow.current_state == WorkflowState.PM_RUNNING
            and opportunity_ref is not None
            and story_ref is not None
        )

        if not is_revision:
            return PMRunContext(
                problem_title=workflow.name,
                problem_description=str(research_artefact.content.get("description", "")),
                research_artefact_id=research_artefact.artefact_id,
                is_revision=False,
                attachments=request_attachments(self._db, workflow_id),
            )

        assert opportunity_ref is not None and story_ref is not None  # narrowed by is_revision
        previous_opportunity = self._artefacts.get_latest_version(opportunity_ref.artefact_id)
        previous_story = self._artefacts.get_latest_version(story_ref.artefact_id)
        revision_comment = self._latest_revision_comment(workflow_id)

        return PMRunContext(
            problem_title=workflow.name,
            problem_description=str(research_artefact.content.get("description", "")),
            research_artefact_id=research_artefact.artefact_id,
            is_revision=True,
            previous_opportunity_content=previous_opportunity.content,
            previous_opportunity_artefact_id=opportunity_ref.artefact_id,
            previous_user_story_content=previous_story.content,
            previous_user_story_artefact_id=story_ref.artefact_id,
            revision_comment=revision_comment,
            attachments=request_attachments(self._db, workflow_id),
        )

    def _latest_revision_comment(self, workflow_id: uuid.UUID) -> str:
        events = self._audit.list_for_workflow(workflow_id)
        for event in reversed(events):
            if event.event_type == AuditEventType.HUMAN_REVISION_REQUESTED:
                metadata = event.event_metadata or {}
                return str(metadata.get("comment") or "")
        return ""  # pragma: no cover - defensive; only called when is_revision is True

    def get_design_run_context(self, workflow_id: uuid.UUID) -> DesignRunContext:
        """Gather everything ``DesignAgentService.run`` needs for this workflow.

        Finds the current USER_STORY artefact on the workflow the same way
        ``get_pm_run_context`` finds the current PRODUCT_OPPORTUNITY/
        USER_STORY pair — by artefact type, from the already-persisted
        artefact set, never from graph state (see
        ``gtaf_factory.orchestrator.graph.state.WorkflowGraphState``'s docstring on
        carrying IDs only, never being the source of truth). Does not
        itself check the workflow's state — ``DesignAgentService.run``
        already enforces ``APPROVED_FOR_DESIGN`` and a genuine human
        approval record, and this method must not duplicate or
        pre-empt that check.
        """
        self._require_workflow(workflow_id)
        artefacts = self._artefacts.get_for_workflow(workflow_id)
        story_ref = next((a for a in artefacts if a.type == ArtefactType.USER_STORY), None)
        if story_ref is None:
            raise InvalidWorkflowOperationError(
                "Workflow has no User Story artefact to run the Design Agent against.",
                workflow_id=workflow_id,
            )
        return DesignRunContext(user_story_artefact_id=story_ref.artefact_id)

    # -- approval / rejection --------------------------------------------------

    def approve_product(
        self, workflow_id: uuid.UUID, approved_by: str, comment: str | None = None
    ) -> Workflow:
        """Approve the PM output: AWAITING_PRODUCT_APPROVAL -> APPROVED_FOR_DESIGN.

        Creates the ``Approval`` record, performs the state transition
        (which is what actually rejects an invalid current state — see
        below), records the ``HUMAN_APPROVAL`` audit event, and creates a
        checkpoint at the new state. All human-actor: the caller
        identity is always recorded as the approver, never an AI/system
        actor, satisfying "AI/system actors must not be allowed to
        approve their own product output" — this service has no code
        path that lets anything but a human-attributed call reach this
        method's ``Approval``/``HUMAN_APPROVAL`` recording.
        """
        workflow = self._require_workflow(workflow_id)

        self._transition_or_conflict(
            workflow, WorkflowState.AWAITING_PRODUCT_APPROVAL, WorkflowState.APPROVED_FOR_DESIGN
        )

        approval = Approval(
            workflow_id=workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.APPROVED,
            approved_by=approved_by,
            comment=comment,
        )
        self._db.add(approval)
        self._db.flush()

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.HUMAN_APPROVAL,
            actor_type=_audit_actor_type(approved_by),
            actor_id=approved_by,
            metadata={"approval_type": str(ApprovalType.PRODUCT_APPROVAL), "comment": comment},
        )

        self._checkpoints.create(
            workflow_id=workflow_id,
            state=workflow.current_state,
            status=CheckpointStatus.VALID,
            artefact_refs=[a.id for a in self._artefacts.get_for_workflow(workflow_id)],
            iteration_count=workflow.iteration_count,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )

        return workflow

    def reject_product(
        self, workflow_id: uuid.UUID, rejected_by: str, comment: str | None = None
    ) -> Workflow:
        """Reject the PM output: AWAITING_PRODUCT_APPROVAL -> PRODUCT_REJECTED.

        A rejected workflow does NOT automatically proceed to Design —
        ``PRODUCT_REJECTED`` has no outgoing transitions in
        ``ALLOWED_TRANSITIONS``, so there is structurally nothing
        this method could do to advance it even if it wanted to.
        """
        workflow = self._require_workflow(workflow_id)

        self._transition_or_conflict(
            workflow, WorkflowState.AWAITING_PRODUCT_APPROVAL, WorkflowState.PRODUCT_REJECTED
        )

        approval = Approval(
            workflow_id=workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.REJECTED,
            approved_by=rejected_by,
            comment=comment,
        )
        self._db.add(approval)
        self._db.flush()

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.HUMAN_REJECTION,
            actor_type=AuditActorType.HUMAN,
            actor_id=rejected_by,
            metadata={"approval_type": str(ApprovalType.PRODUCT_APPROVAL), "comment": comment},
        )

        self._checkpoints.create(
            workflow_id=workflow_id,
            state=workflow.current_state,
            status=CheckpointStatus.VALID,
            artefact_refs=[a.id for a in self._artefacts.get_for_workflow(workflow_id)],
            iteration_count=workflow.iteration_count,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )

        return workflow

    def request_product_revision(
        self, workflow_id: uuid.UUID, requested_by: str, comment: str
    ) -> Workflow:
        """Request a revision of the PM output: AWAITING_PRODUCT_APPROVAL -> PM_RUNNING.

        A revision request is neither an approval nor a rejection — the
        workflow keeps going, back through the PM Agent, rather than
        stopping. This method only records the
        decision, the audit trail, and the state transition; it does
        NOT itself invoke the PM Agent — running the PM Agent again
        (with this revision's ``comment`` as its feedback) is a separate
        step, consistent with how creating a workflow does not
        automatically run the PM Agent either (see ``create_workflow``).
        The caller (the API layer) is expected to call
        ``gtaf_factory.orchestrator.pm.PMAgentService.run`` with ``revision=...``
        immediately after this succeeds, mirroring how the initial PM
        run already requires an explicit trigger.

        ``comment`` is required (unlike ``approve_product``/
        ``reject_product``'s optional comment) — a revision request
        without any indication of what should change gives the PM Agent
        nothing to act on, so the API layer's request schema enforces
        this is non-empty before it ever reaches this method.
        """
        workflow = self._require_workflow(workflow_id)

        self._transition_or_conflict(
            workflow, WorkflowState.AWAITING_PRODUCT_APPROVAL, WorkflowState.PM_RUNNING
        )

        approval = Approval(
            workflow_id=workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.REVISION_REQUESTED,
            approved_by=requested_by,
            comment=comment,
        )
        self._db.add(approval)
        self._db.flush()

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.HUMAN_REVISION_REQUESTED,
            actor_type=AuditActorType.HUMAN,
            actor_id=requested_by,
            metadata={"approval_type": str(ApprovalType.PRODUCT_APPROVAL), "comment": comment},
        )

        self._checkpoints.create(
            workflow_id=workflow_id,
            state=workflow.current_state,
            status=CheckpointStatus.VALID,
            artefact_refs=[a.id for a in self._artefacts.get_for_workflow(workflow_id)],
            iteration_count=workflow.iteration_count,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )

        return workflow

    # -- the optional design gate ----------------------------------------------

    def approve_design(
        self, workflow_id: uuid.UUID, approved_by: str, comment: str | None = None
    ) -> Workflow:
        """Record a person's approval of the Design Agent's output (the workflow is at
        ``DESIGN_COMPLETE``).

        The approval is a record, not a transition: moving on to ``READY_FOR_IMPLEMENTATION`` is
        the deterministic readiness gate's job (``DesignReadinessService.advance_to_ready``), which
        the caller runs next, so an approved design still has to pass it.
        """
        workflow = self._require_design_decision_state(workflow_id, "approve the design")
        self._record_design_decision(
            workflow,
            ApprovalDecision.APPROVED,
            AuditEventType.HUMAN_APPROVAL,
            approved_by,
            comment,
        )
        return workflow

    def reject_design(
        self, workflow_id: uuid.UUID, rejected_by: str, comment: str | None = None
    ) -> Workflow:
        """Reject the design: ``DESIGN_COMPLETE -> CANCELLED``. The workflow ends here.

        There is no "design rejected" state; the existing cancellation edge is used, and the
        ``DESIGN_APPROVAL`` / ``REJECTED`` record says why.
        """
        workflow = self._require_design_decision_state(workflow_id, "reject the design")
        self._transition_or_conflict(
            workflow, WorkflowState.DESIGN_COMPLETE, WorkflowState.CANCELLED
        )
        self._record_design_decision(
            workflow,
            ApprovalDecision.REJECTED,
            AuditEventType.HUMAN_REJECTION,
            rejected_by,
            comment,
        )
        return workflow

    def request_design_revision(
        self, workflow_id: uuid.UUID, requested_by: str, comment: str
    ) -> Workflow:
        """Send the design back: ``DESIGN_COMPLETE -> DESIGN_RUNNING``, with the person's comment.

        Records the decision only; running the Design Agent again is the caller's next step
        (``gtaf_factory.orchestrator.workflows.stages.run_design_stage`` finds the comment through
        ``get_design_revision_context``). ``comment`` is required: a revision without it gives the
        agent nothing to act on.
        """
        workflow = self._require_design_decision_state(workflow_id, "request a design revision")
        self._transition_or_conflict(
            workflow, WorkflowState.DESIGN_COMPLETE, WorkflowState.DESIGN_RUNNING
        )
        self._record_design_decision(
            workflow,
            ApprovalDecision.REVISION_REQUESTED,
            AuditEventType.HUMAN_REVISION_REQUESTED,
            requested_by,
            comment,
        )
        return workflow

    def get_design_revision_context(self, workflow_id: uuid.UUID) -> DesignRevisionContext | None:
        """The pending design revision of this workflow, or ``None`` when there is none.

        Derived only from stored state, like ``get_pm_run_context``: the workflow is
        ``DESIGN_RUNNING``, a Design already exists, and the latest design-gate decision is a
        revision request (``request_design_revision`` is the only thing that produces that
        combination). Reading it back means the person states the change once, and a revision
        interrupted by a crash or Ctrl+C resumes as a revision.
        """
        workflow = self._require_workflow(workflow_id)
        if workflow.current_state is not WorkflowState.DESIGN_RUNNING:
            return None
        artefacts = self._artefacts.get_for_workflow(workflow_id)
        design_ref = next((a for a in artefacts if a.type == ArtefactType.DESIGN), None)
        if design_ref is None:
            return None
        latest = self._db.scalars(
            select(Approval)
            .where(
                Approval.workflow_id == workflow_id,
                Approval.approval_type == ApprovalType.DESIGN_APPROVAL,
            )
            .order_by(Approval.timestamp.desc())
        ).first()
        if latest is None or latest.decision is not ApprovalDecision.REVISION_REQUESTED:
            return None
        previous = self._artefacts.get_latest_version(design_ref.artefact_id)
        return DesignRevisionContext(
            previous_design=previous.content,
            design_artefact_id=design_ref.artefact_id,
            comment=latest.comment or "",
        )

    def _require_design_decision_state(self, workflow_id: uuid.UUID, what: str) -> Workflow:
        workflow = self._require_workflow(workflow_id)
        if workflow.current_state is not WorkflowState.DESIGN_COMPLETE:
            raise InvalidWorkflowOperationError(
                f"Cannot {what}: the workflow is at {workflow.current_state}, "
                f"not {WorkflowState.DESIGN_COMPLETE}.",
                workflow_id=workflow_id,
            )
        return workflow

    def _record_design_decision(
        self,
        workflow: Workflow,
        decision: ApprovalDecision,
        event_type: AuditEventType,
        actor: str,
        comment: str | None,
    ) -> None:
        """The ``Approval`` row, the audit event and the checkpoint of one design-gate decision."""
        self._db.add(
            Approval(
                workflow_id=workflow.workflow_id,
                approval_type=ApprovalType.DESIGN_APPROVAL,
                decision=decision,
                approved_by=actor,
                comment=comment,
            )
        )
        self._db.flush()
        self._audit.record(
            workflow_id=workflow.workflow_id,
            event_type=event_type,
            actor_type=_audit_actor_type(actor),
            actor_id=actor,
            metadata={"approval_type": str(ApprovalType.DESIGN_APPROVAL), "comment": comment},
        )
        self._checkpoints.create(
            workflow_id=workflow.workflow_id,
            state=workflow.current_state,
            status=CheckpointStatus.VALID,
            artefact_refs=[a.id for a in self._artefacts.get_for_workflow(workflow.workflow_id)],
            iteration_count=workflow.iteration_count,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )

    def cancel_workflow(
        self, workflow_id: uuid.UUID, cancelled_by: str, comment: str | None = None
    ) -> Workflow:
        """Cancel a workflow: current_state -> CANCELLED.

        Unlike approve/reject/revision, cancellation is not restricted to
        one specific ``expected_state`` — the state machine already
        defines which states can reach ``CANCELLED``
        (``gtaf_factory.orchestrator.state_machine.transitions.ALLOWED_TRANSITIONS``,
        every active/non-terminal state) and is the single source of
        truth for that list; this method does not duplicate it, it just
        asks the machine and reports 409 if the current state can't
        reach ``CANCELLED``. ``CANCELLED`` has no outgoing transitions,
        so a cancelled workflow cannot be revived by this or any other
        method.

        Recorded with ``approval_type=PRODUCT_APPROVAL``: the only
        ``ApprovalType`` cancellation concerns is the product
        approval gate; a separate type for cancellation-from-any-state
        would add nothing while cancellation is exposed only alongside
        the product approval endpoints.
        """
        workflow = self._require_workflow(workflow_id)
        self._refuse_if_waiting_for_human(workflow, "cancel it")

        try:
            self._make_state_machine().transition(self._db, workflow, WorkflowState.CANCELLED)
        except InvalidWorkflowTransitionError as exc:
            raise InvalidWorkflowOperationError(str(exc), workflow_id=workflow_id) from exc

        approval = Approval(
            workflow_id=workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.CANCELLED,
            approved_by=cancelled_by,
            comment=comment,
        )
        self._db.add(approval)
        self._db.flush()

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.WORKFLOW_CANCELLED,
            actor_type=AuditActorType.HUMAN,
            actor_id=cancelled_by,
            metadata={"comment": comment},
        )

        self._checkpoints.create(
            workflow_id=workflow_id,
            state=workflow.current_state,
            status=CheckpointStatus.VALID,
            artefact_refs=[a.id for a in self._artefacts.get_for_workflow(workflow_id)],
            iteration_count=workflow.iteration_count,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )

        return workflow

    def _transition_or_conflict(
        self, workflow: Workflow, expected_state: WorkflowState, target_state: WorkflowState
    ) -> Workflow:
        """Run a state transition, raising a 409-mappable error with a clear message
        if the workflow isn't in ``expected_state`` (or the transition is otherwise
        invalid) rather than surfacing the lower-level state-machine exception
        directly to the API layer.
        """
        if workflow.current_state != expected_state:
            raise InvalidWorkflowOperationError(
                f"Cannot transition workflow from {workflow.current_state} "
                f"to {target_state}: expected current state {expected_state}.",
                workflow_id=workflow.workflow_id,
            )
        try:
            return self._make_state_machine().transition(self._db, workflow, target_state)
        except InvalidWorkflowTransitionError as exc:
            raise InvalidWorkflowOperationError(str(exc), workflow_id=workflow.workflow_id) from exc

    # -- human intervention ---------------------------------------------------

    def _refuse_if_waiting_for_human(self, workflow: Workflow, what: str) -> None:
        """A workflow in HUMAN_INTERVENTION_REQUIRED leaves it only through a human's resolution:
        the generic resume and cancel endpoints must not move or "resume" it."""
        if workflow.current_state is WorkflowState.HUMAN_INTERVENTION_REQUIRED:
            raise InvalidWorkflowOperationError(
                f"Cannot {what}: the workflow is waiting for a human decision "
                "(HUMAN_INTERVENTION_REQUIRED). Decide it with "
                f"POST /workflows/{workflow.workflow_id}/resolve-intervention "
                "(grant_additional_iterations, cancel or mark_failed).",
                workflow_id=workflow.workflow_id,
            )

    def resolve_intervention(
        self,
        workflow_id: uuid.UUID,
        *,
        decision: InterventionDecision,
        resolved_by: str,
        comment: str | None = None,
        additional_iterations: int | None = None,
        actor_type: str = HUMAN_ACTOR_TYPE,
        policy: PolicyEngine | None = None,
        automation: Any = None,
    ) -> InterventionResult:
        """A human's decision on a workflow in ``HUMAN_INTERVENTION_REQUIRED``.

        * ``grant_additional_iterations`` (1 up to ``review_loop.max_granted_iterations``): adds
          that many engineering runs to *this workflow's* allowance
          (``Workflow.granted_iterations``; the policy file is untouched) and sends it to
          ``CHANGES_REQUIRED``, from where the
          engineering step makes the normal, limit-guarded ``CHANGES_REQUIRED ->
          ENGINEERING_RUNNING`` transition. (It does not jump straight to ``ENGINEERING_RUNNING``:
          ``run_engineering`` starts corrections from ``CHANGES_REQUIRED``, and an
          ``ENGINEERING_RUNNING`` workflow with nothing running would look like a crashed run.)
        * ``cancel``: ``CANCELLED``.   * ``mark_failed``: ``FAILED``.

        Records an ``Approval`` (type ``INTERVENTION_RESOLUTION``: identity, timestamp, decision,
        comment; grant = APPROVED, cancel = CANCELLED, mark_failed = REJECTED), an
        ``INTERVENTION_RESOLVED`` audit event (and ``ITERATIONS_GRANTED`` for a grant) and a
        checkpoint. The state machine only lets the workflow leave the state with this approval's
        id.
        Refuses a non-human actor (``InterventionNotAllowedError``), a workflow in another state
        (``InvalidWorkflowOperationError``) and a malformed grant (``InvalidInterventionError``).
        """
        workflow = self._require_workflow(workflow_id)
        audit_actor = AuditActorType.HUMAN
        if actor_type.strip().lower() == "automation":
            # Full automation's own, explicit door (gtaf_factory.automation.authority).
            from gtaf_factory.automation.authority import AutomationNotAllowedError, verify

            try:
                verify(self._db, automation, workflow_id)
            except AutomationNotAllowedError as exc:
                raise InterventionNotAllowedError(
                    f"Full automation may not resolve this intervention: {exc}.",
                    workflow_id=workflow_id,
                ) from exc
            resolved_by = automation.actor_id
            audit_actor = AuditActorType.SYSTEM
        elif actor_type.strip().lower() != HUMAN_ACTOR_TYPE or not is_human_actor_id(resolved_by):
            raise InterventionNotAllowedError(
                "Only an authenticated human may resolve a human intervention: "
                f"{resolved_by!r} (actor type {actor_type!r}) is not one.",
                workflow_id=workflow_id,
            )
        if workflow.current_state is not WorkflowState.HUMAN_INTERVENTION_REQUIRED:
            raise InvalidWorkflowOperationError(
                f"Cannot resolve an intervention: the workflow is in {workflow.current_state}, "
                "not HUMAN_INTERVENTION_REQUIRED.",
                workflow_id=workflow_id,
            )
        spec = (policy or default_policy()).review_loop()
        granted: int | None = None
        if decision is InterventionDecision.GRANT_ADDITIONAL_ITERATIONS:
            if additional_iterations is None:
                additional_iterations = DEFAULT_GRANTED_ITERATIONS
            if (
                not isinstance(additional_iterations, int)
                or isinstance(additional_iterations, bool)
                or not 1 <= additional_iterations <= spec.max_granted_iterations
            ):
                raise InvalidInterventionError(
                    "additional_iterations must be an integer from 1 up to "
                    f"{spec.max_granted_iterations} (review_loop.max_granted_iterations).",
                    workflow_id=workflow_id,
                )
            granted = additional_iterations
        elif additional_iterations is not None:
            raise InvalidInterventionError(
                "additional_iterations only applies to "
                f"{InterventionDecision.GRANT_ADDITIONAL_ITERATIONS.value}.",
                workflow_id=workflow_id,
            )

        approval_decision = {
            InterventionDecision.GRANT_ADDITIONAL_ITERATIONS: ApprovalDecision.APPROVED,
            InterventionDecision.CANCEL: ApprovalDecision.CANCELLED,
            InterventionDecision.MARK_FAILED: ApprovalDecision.REJECTED,
        }[decision]
        target = RESOLUTION_TARGET[approval_decision]
        from_state = workflow.current_state

        approval = Approval(
            workflow_id=workflow_id,
            approval_type=ApprovalType.INTERVENTION_RESOLUTION,
            decision=approval_decision,
            approved_by=resolved_by.strip(),
            comment=comment,
            timestamp=datetime.now(UTC),
        )
        self._db.add(approval)
        self._db.flush()
        if granted is not None:
            workflow.granted_iterations = int(workflow.granted_iterations or 0) + granted
            self._db.add(workflow)
            self._db.flush()

        try:
            self._make_state_machine(spec.max_engineering_iterations).transition(
                self._db, workflow, target, resolution_approval_id=approval.approval_id
            )
        except InvalidWorkflowTransitionError as exc:
            # The guard refused and committed its own audit record, which also stored this
            # decision's approval row and grant: take both back, nothing of it may survive.
            self._db.rollback()
            stored = self._db.get(Approval, approval.approval_id)
            if stored is not None:
                self._db.delete(stored)
            if granted is not None:
                current = self._db.get(Workflow, workflow_id)
                if current is not None:
                    current.granted_iterations = max(0, current.granted_iterations - granted)
            self._db.commit()
            raise InvalidWorkflowOperationError(str(exc), workflow_id=workflow_id) from exc

        metadata = {
            "decision": decision.value,
            "approval_id": str(approval.approval_id),
            "comment": comment,
            "from_state": str(from_state),
            "to_state": str(workflow.current_state),
            "granted": granted,
            "granted_iterations_total": workflow.granted_iterations,
            "allowed_iterations": allowed_iterations(workflow, spec.max_engineering_iterations),
            "iteration_count": workflow.iteration_count,
        }
        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.INTERVENTION_RESOLVED,
            actor_type=audit_actor,
            actor_id=resolved_by.strip(),
            metadata={"event": "intervention_resolved", **metadata},
        )
        if granted is not None:
            self._audit.record(
                workflow_id=workflow_id,
                event_type=AuditEventType.ITERATIONS_GRANTED,
                actor_type=audit_actor,
                actor_id=resolved_by.strip(),
                metadata={"event": "iterations_granted", **metadata},
            )
        self._checkpoints.create(
            workflow_id=workflow_id,
            state=workflow.current_state,
            status=(
                CheckpointStatus.FAILED
                if workflow.current_state is WorkflowState.FAILED
                else CheckpointStatus.VALID
            ),
            artefact_refs=[a.id for a in self._artefacts.get_for_workflow(workflow_id)],
            iteration_count=workflow.iteration_count,
            orchestrator_context={
                "step": "intervention_resolution",
                "decision": decision.value,
                "approval_id": str(approval.approval_id),
                "granted": granted,
            },
            error_message="marked failed by a human"
            if decision is InterventionDecision.MARK_FAILED
            else None,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )
        return InterventionResult(
            workflow=workflow, approval=approval, decision=decision, granted=granted
        )

    # -- resume ------------------------------------------------------------------

    @in_stage("resume")
    def resume_workflow(
        self, workflow_id: uuid.UUID, *, policy: PolicyEngine | None = None
    ) -> WorkflowDetail:
        """Resume an interrupted workflow from its latest valid checkpoint.

        Does NOT restart from NEW and does NOT regenerate artefacts:
        1. Load the workflow (404 if missing).
        2. Reject resume if the workflow is already in a terminal state
           (``_TERMINAL_STATES``) — nothing to resume; a completed, failed or
           cancelled workflow is never "blindly restarted".
        3. Load the latest ``VALID`` checkpoint
           (``CheckpointService.get_latest_valid`` raises
           ``NoResumableCheckpointError`` if none exists — never silently
           falls back to ``NEW``).
        4. Confirm the checkpoint belongs to this workflow (guaranteed by
           the query itself, since it filters on ``workflow_id`` — but
           asserted explicitly here as a defensive check against future
           refactors).
        5. The persisted ``Workflow.current_state`` is already the
           source of truth (an interruption is a process crash, not a
           database corruption — the last successfully committed state
           transition is still exactly what's in the row). Resume's job
           is to confirm that state is consistent with the checkpoint,
           record the resume event, and hand back the already-persisted
           artefacts for whatever orchestrator picks the workflow back
           up — no artefact is recreated.
        6. Record a ``WORKFLOW_RESUMED`` audit event and persist a new
           checkpoint reflecting the resumed state.
        """
        workflow = self._require_workflow(workflow_id)
        self._refuse_if_waiting_for_human(workflow, "resume it")

        if policy is not None and workflow.current_state is WorkflowState.FAILED:
            # A failed engineering step can be restored to the state it started from.
            # Refused (409) unless the failure allows an automatic resume; anything that
            # needs a human goes through ``resume_engineering`` with an explicit override.
            from gtaf_factory.orchestrator.engineer.resume import (
                ResumeRefusedError,
                has_engineering_run,
                prepare_resume,
            )

            if has_engineering_run(self._db, workflow_id):
                try:
                    prepare_resume(self._db, workflow_id, policy=policy, record_resumed_event=False)
                except ResumeRefusedError as exc:
                    raise InvalidWorkflowOperationError(str(exc), workflow_id=workflow_id) from exc

        if workflow.current_state in _TERMINAL_STATES:
            raise InvalidWorkflowOperationError(
                f"Cannot resume workflow in terminal state {workflow.current_state}.",
                workflow_id=workflow_id,
            )

        # Raises NoResumableCheckpointError if none exists — propagates to
        # the API layer uncaught here; never silently falls back to NEW.
        checkpoint = self._checkpoints.get_latest_valid(workflow_id)

        if checkpoint.workflow_id != workflow_id:  # pragma: no cover - defensive
            raise InvalidWorkflowOperationError(
                "Checkpoint does not belong to this workflow.", workflow_id=workflow_id
            )

        artefacts = self._artefacts.get_for_workflow(workflow_id)

        self._audit.record(
            workflow_id=workflow_id,
            event_type=AuditEventType.WORKFLOW_RESUMED,
            actor_type=AuditActorType.SYSTEM,
            metadata={
                "resumed_from_checkpoint_id": str(checkpoint.checkpoint_id),
                "resumed_at_state": str(checkpoint.state),
                "current_state": str(workflow.current_state),
            },
        )

        new_checkpoint = self._checkpoints.create(
            workflow_id=workflow_id,
            state=workflow.current_state,
            status=CheckpointStatus.VALID,
            artefact_refs=[a.id for a in artefacts],
            iteration_count=workflow.iteration_count,
            orchestrator_context=checkpoint.orchestrator_context,
            actor_type=AuditActorType.SYSTEM,
            record_audit_event=False,
        )

        return WorkflowDetail(
            workflow=workflow, latest_checkpoint=new_checkpoint, artefact_refs=artefacts
        )
