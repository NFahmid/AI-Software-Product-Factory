"""Workflow control endpoints.

Thin HTTP layer only: validates the request via Pydantic schemas,
delegates every piece of actual behaviour to
``gtaf_factory.orchestrator.workflows.service.WorkflowService``, maps domain
exceptions to HTTP status codes, and commits the transaction on success.
No business logic (state-transition rules, artefact/audit/checkpoint
persistence) lives in this file; it is in ``orchestrator/``.
"""

import uuid
from collections.abc import Generator

from fastapi import APIRouter, Depends, HTTPException, status
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.orm import Session

from gtaf_factory.agents.design.agent import DesignAgent
from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.api.dependencies import get_human_decider
from gtaf_factory.api.errors import agent_failure
from gtaf_factory.api.policy import check_product_decision, get_policy_engine
from gtaf_factory.api.schemas.audit import AuditEventResponse, AuditHistoryResponse
from gtaf_factory.api.schemas.mr_review import (
    AddressMrCommentsRequest,
    AddressMrCommentsResponse,
    MrStatusResponse,
    MrThreadInfo,
    SyncMrResponse,
)
from gtaf_factory.api.schemas.workflow import (
    ApprovalRequest,
    ApprovalResponse,
    ArtefactRef,
    CancelRequest,
    ChangeSetDecisionRequest,
    ChangeSetDecisionResponse,
    ChangeSetItem,
    CheckpointSummary,
    CostGrantRequest,
    CostGrantResponse,
    CostSummaryInfo,
    DesignRunResponse,
    EscalationInfo,
    IterationLimitInfo,
    PendingChangeSetResponse,
    PMRunResponse,
    ResolveInterventionRequest,
    ResolveInterventionResponse,
    ResumeResponse,
    RevisionRequest,
    WorkflowCreateRequest,
    WorkflowCreateResponse,
    WorkflowResponse,
)
from gtaf_factory.database.models.approval import ApprovalDecision
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.database.session import get_db
from gtaf_factory.integrations.llm.factory import build_llm_provider
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.checkpoints.exceptions import NoResumableCheckpointError
from gtaf_factory.orchestrator.costs import WorkflowCost
from gtaf_factory.orchestrator.costs import cap as cost_cap
from gtaf_factory.orchestrator.design.exceptions import (
    DesignGenerationFailedError,
    DesignReadinessCheckFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.design.markdown import render_design_markdown
from gtaf_factory.orchestrator.design.readiness import DesignReadinessService
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.graph.checkpointer import get_graph_checkpointer
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.pm.exceptions import (
    InvalidWorkflowStateError,
    PMGenerationFailedError,
)
from gtaf_factory.orchestrator.pm.service import PMAgentService
from gtaf_factory.orchestrator.repo_profile.factory import build_repo_profile_service
from gtaf_factory.orchestrator.repo_profile.service import (
    RepoOnboardingFailedError,
    RepoProfileService,
)
from gtaf_factory.orchestrator.workflows.change_set import (
    ChangeSetDecision,
    ChangeSetService,
    pending_change_set,
)
from gtaf_factory.orchestrator.workflows.exceptions import (
    InvalidWorkflowOperationError,
    WorkflowNotFoundError,
)
from gtaf_factory.orchestrator.workflows.intervention import (
    InterventionDecision,
    InterventionNotAllowedError,
    InvalidInterventionError,
    is_human_actor_id,
)
from gtaf_factory.orchestrator.workflows.service import WorkflowDetail, WorkflowService
from gtaf_factory.orchestrator.workflows.stages import run_design_stage, run_pm_stage
from gtaf_factory.policy_engine import PolicyEngine

router = APIRouter(prefix="/workflows", tags=["workflows"])


def get_workflow_service(db: Session = Depends(get_db)) -> Generator[WorkflowService, None, None]:
    """Per-request ``WorkflowService`` bound to the per-request session from ``get_db``."""
    yield WorkflowService(db)


def get_artefact_service(db: Session = Depends(get_db)) -> ArtefactService:
    """Per-request ``ArtefactService`` bound to the per-request session from ``get_db``.

    Used by the graph-driven run-pm/run-design routes to re-read the
    artefact rows (for their current ``version``) that a graph node's
    result only identifies by id — graph state deliberately carries IDs,
    not artefact content or version numbers (see
    ``gtaf_factory.orchestrator.graph.state``), so the route re-fetches them the same
    way any other artefact-referencing endpoint would.
    """
    return ArtefactService(db)


def _to_cost_summary(cost: WorkflowCost | None) -> CostSummaryInfo | None:
    return None if cost is None else CostSummaryInfo.model_validate(cost.to_dict())


def _to_workflow_response(detail: WorkflowDetail) -> WorkflowResponse:
    workflow = detail.workflow
    latest_checkpoint = (
        CheckpointSummary(
            checkpoint_id=detail.latest_checkpoint.checkpoint_id,
            state=str(detail.latest_checkpoint.state),
            status=str(detail.latest_checkpoint.status),
            iteration_count=detail.latest_checkpoint.iteration_count,
            created_at=detail.latest_checkpoint.created_at,
        )
        if detail.latest_checkpoint is not None
        else None
    )
    limit = detail.iteration_limit
    report = detail.escalation_report
    return WorkflowResponse(
        workflow_id=workflow.workflow_id,
        name=workflow.name,
        status=str(workflow.status),
        current_state=str(workflow.current_state),
        iteration_count=workflow.iteration_count,
        created_at=workflow.created_at,
        updated_at=workflow.updated_at,
        latest_checkpoint=latest_checkpoint,
        artefacts=[
            ArtefactRef(
                id=a.id,
                artefact_id=a.artefact_id,
                type=str(a.type),
                version=a.version,
                status=str(a.status),
            )
            for a in detail.artefact_refs
        ],
        iteration_limit=(
            IterationLimitInfo(
                iteration_count=limit.iteration_count,
                max_engineering_iterations=limit.max_engineering_iterations,
                granted_iterations=limit.granted_iterations,
                allowed_iterations=limit.allowed_iterations,
                limit_reached=limit.limit_reached,
            )
            if limit is not None
            else None
        ),
        escalation=(
            EscalationInfo(
                reason=str(report.content.get("reason")),
                outcome=str(report.content.get("outcome")),
                report_artefact_id=report.artefact_id,
                report_version=report.version,
                report=report.content,
            )
            if report is not None
            else None
        ),
        cost_summary=_to_cost_summary(detail.cost),
    )


@router.post(
    "",
    response_model=WorkflowCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new workflow",
    description=(
        "Creates a new workflow at state NEW, persists the human problem "
        "statement as the initial RESEARCH artefact, records a "
        "WORKFLOW_CREATED audit event, and writes the initial checkpoint. "
        "Does NOT run the pipeline — the workflow must be advanced by "
        "future agent/orchestrator calls."
    ),
    responses={422: {"description": "Invalid request payload"}},
)
def create_workflow(
    payload: WorkflowCreateRequest, service: WorkflowService = Depends(get_workflow_service)
) -> WorkflowCreateResponse:
    workflow = service.create_workflow(
        title=payload.title,
        description=payload.description,
        source=payload.source,
        context=payload.context,
    )
    service.commit()
    return WorkflowCreateResponse(
        workflow_id=workflow.workflow_id,
        status="created",
        current_state=str(workflow.current_state),
    )


@router.get(
    "/{workflow_id}",
    response_model=WorkflowResponse,
    summary="Inspect a workflow",
    description=(
        "Returns the current persisted state of a workflow: its state, "
        "status, iteration count, timestamps, latest checkpoint, and "
        "current artefact references, how far it is through its engineering-run "
        "limit (iteration_limit) and, once it has been escalated to a human, "
        "the latest escalation report (escalation)."
    ),
    responses={404: {"description": "Workflow not found"}},
)
def get_workflow(
    workflow_id: uuid.UUID,
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> WorkflowResponse:
    try:
        detail = service.get_workflow(workflow_id, policy=engine)
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _to_workflow_response(detail)


@router.post(
    "/{workflow_id}/approve-product",
    response_model=ApprovalResponse,
    summary="Approve the product/backlog output",
    description=(
        "Human-only action. Requires an X-Actor-Id header identifying "
        "the human approver — the server never trusts a client-supplied "
        "identity from the request body (see api.dependencies."
        "get_human_actor_id). Transitions the workflow from "
        "AWAITING_PRODUCT_APPROVAL to APPROVED_FOR_DESIGN, records an "
        "Approval row and a HUMAN_APPROVAL audit event, and writes a "
        "checkpoint at the new state. Does NOT invoke the Design Agent — "
        "call POST /workflows/{workflow_id}/run-design next to actually "
        "generate the Design artefact, mirroring how run-pm is always a "
        "separate explicit call from workflow creation/revision."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        404: {"description": "Workflow not found"},
        409: {"description": "Workflow is not in AWAITING_PRODUCT_APPROVAL"},
    },
)
def approve_product(
    workflow_id: uuid.UUID,
    payload: ApprovalRequest,
    actor_id: str = Depends(get_human_decider),
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ApprovalResponse:
    check_product_decision(engine, "approve", payload.comment, str(workflow_id))
    workflow = _run_or_map_errors(
        lambda: service.approve_product(workflow_id, approved_by=actor_id, comment=payload.comment),
        service,
    )
    return ApprovalResponse(
        workflow_id=workflow.workflow_id,
        current_state=str(workflow.current_state),
        decision=str(ApprovalDecision.APPROVED),
        approved_by=actor_id,
    )


@router.post(
    "/{workflow_id}/reject-product",
    response_model=ApprovalResponse,
    summary="Reject the product/backlog output",
    description=(
        "Human-only action. Requires an X-Actor-Id header identifying "
        "the human. Transitions the workflow from "
        "AWAITING_PRODUCT_APPROVAL to PRODUCT_REJECTED (a terminal state "
        "— the workflow does NOT automatically proceed to Design or "
        "retry), records an Approval row (decision=REJECTED) and a "
        "HUMAN_REJECTION audit event, and writes a checkpoint."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        404: {"description": "Workflow not found"},
        409: {"description": "Workflow is not in AWAITING_PRODUCT_APPROVAL"},
    },
)
def reject_product(
    workflow_id: uuid.UUID,
    payload: ApprovalRequest,
    actor_id: str = Depends(get_human_decider),
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ApprovalResponse:
    check_product_decision(engine, "reject", payload.comment, str(workflow_id))
    workflow = _run_or_map_errors(
        lambda: service.reject_product(workflow_id, rejected_by=actor_id, comment=payload.comment),
        service,
    )
    return ApprovalResponse(
        workflow_id=workflow.workflow_id,
        current_state=str(workflow.current_state),
        decision=str(ApprovalDecision.REJECTED),
        approved_by=actor_id,
        cost_summary=_to_cost_summary(service.cost_summary(workflow_id)),
    )


@router.post(
    "/{workflow_id}/request-product-revision",
    response_model=ApprovalResponse,
    summary="Request a revision of the product/backlog output",
    description=(
        "Human-only action. Requires an X-Actor-Id header identifying "
        "the human, and a required, non-empty comment describing what "
        "should change. Transitions the workflow from "
        "AWAITING_PRODUCT_APPROVAL to PM_RUNNING, records an Approval "
        "row (decision=REVISION_REQUESTED) and a "
        "HUMAN_REVISION_REQUESTED audit event, and writes a checkpoint. "
        "This is neither an approval nor a rejection — it sends the "
        "workflow back through the PM Agent rather than stopping it. "
        "Does NOT itself run the PM Agent — call POST "
        "/workflows/{workflow_id}/run-pm next to actually generate the "
        "revised artefacts."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        404: {"description": "Workflow not found"},
        409: {"description": "Workflow is not in AWAITING_PRODUCT_APPROVAL"},
        422: {"description": "Missing/empty revision comment"},
    },
)
def request_product_revision(
    workflow_id: uuid.UUID,
    payload: RevisionRequest,
    actor_id: str = Depends(get_human_decider),
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ApprovalResponse:
    check_product_decision(engine, "request_revision", payload.comment, str(workflow_id))
    workflow = _run_or_map_errors(
        lambda: service.request_product_revision(
            workflow_id, requested_by=actor_id, comment=payload.comment
        ),
        service,
    )
    return ApprovalResponse(
        workflow_id=workflow.workflow_id,
        current_state=str(workflow.current_state),
        decision=str(ApprovalDecision.REVISION_REQUESTED),
        approved_by=actor_id,
    )


@router.post(
    "/{workflow_id}/cancel",
    response_model=ApprovalResponse,
    summary="Cancel the workflow",
    description=(
        "Human-only action. Requires an X-Actor-Id header identifying "
        "the human. Transitions the workflow to CANCELLED from whichever "
        "active state it is currently in (per the existing state "
        "machine's cancellation rules), records an Approval row "
        "(decision=CANCELLED) and a WORKFLOW_CANCELLED audit event, and "
        "writes a checkpoint. CANCELLED has no outgoing transitions — "
        "the workflow does not continue automatically."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        404: {"description": "Workflow not found"},
        409: {"description": "Workflow is already in a terminal state"},
    },
)
def cancel_workflow(
    workflow_id: uuid.UUID,
    payload: CancelRequest,
    actor_id: str = Depends(get_human_decider),
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ApprovalResponse:
    check_product_decision(engine, "cancel", payload.comment, str(workflow_id))
    workflow = _run_or_map_errors(
        lambda: service.cancel_workflow(
            workflow_id, cancelled_by=actor_id, comment=payload.comment
        ),
        service,
    )
    return ApprovalResponse(
        workflow_id=workflow.workflow_id,
        current_state=str(workflow.current_state),
        decision=str(ApprovalDecision.CANCELLED),
        approved_by=actor_id,
        cost_summary=_to_cost_summary(service.cost_summary(workflow_id)),
    )


def get_pm_agent_service(db: Session = Depends(get_db)) -> PMAgentService:
    """Per-request ``PMAgentService`` bound to the per-request session from ``get_db``.

    Constructs the real ``PMAgent`` on top of the configured
    ``LLMProvider`` (``gtaf_factory.integrations.llm.factory.build_llm_provider``) —
    this is the only place in the control layer that touches the LLM
    provider, exactly like every other agent-invoking entry point in
    this codebase (see orchestrator/pm/service.py's own module docstring
    on agents never being reached except through an orchestration
    service).
    """
    return PMAgentService(db, PMAgent(build_llm_provider()))


def get_design_agent_service(db: Session = Depends(get_db)) -> DesignAgentService:
    """Per-request ``DesignAgentService``, mirroring ``get_pm_agent_service`` above."""
    return DesignAgentService(db, DesignAgent(build_llm_provider()))


def get_design_readiness_service(db: Session = Depends(get_db)) -> DesignReadinessService:
    """Per-request ``DesignReadinessService``, bound to the same per-request session."""
    return DesignReadinessService(db)


def get_repo_profile_service(db: Session = Depends(get_db)) -> RepoProfileService | None:
    """Per-request repo profile step (runs before the PM Agent), or ``None`` when it cannot run.

    ``None`` unless profiling is enabled and the GitLab settings for the target project are
    complete (see ``gtaf_factory.orchestrator.repo_profile.factory``); the PM Agent then runs without one.
    """
    return build_repo_profile_service(db, build_llm_provider)


def get_graph_deps(
    db: Session = Depends(get_db),
    workflow_service: WorkflowService = Depends(get_workflow_service),
    pm_service: PMAgentService = Depends(get_pm_agent_service),
    design_service: DesignAgentService = Depends(get_design_agent_service),
    design_readiness_service: DesignReadinessService = Depends(get_design_readiness_service),
    repo_profile_service: RepoProfileService | None = Depends(get_repo_profile_service),
) -> GraphDeps:
    """Per-request ``GraphDeps`` bundle, every service bound to the same
    ``Session`` (``get_db``) so a graph run and the route's own direct
    service calls share one unit of work/transaction, exactly like every
    other multi-service route in this file.
    """
    del db  # bound implicitly through the services above; kept for clarity
    return GraphDeps(
        workflow_service=workflow_service,
        pm_service=pm_service,
        design_service=design_service,
        design_readiness_service=design_readiness_service,
        repo_profile_service=repo_profile_service,
    )


@router.post(
    "/{workflow_id}/run-pm",
    response_model=PMRunResponse,
    summary="Run the Product Manager Agent for this workflow",
    description=(
        "Runs the PM Agent against the workflow's original problem "
        "statement (from NEW) or, if a revision was just requested (from "
        "PM_RUNNING with a pending REVISION_REQUESTED Approval), against "
        "the previous product artefacts plus the human's revision "
        "comment. Validates the output against the existing schema/"
        "reference validator, persists it (a first run creates new "
        "PRODUCT_OPPORTUNITY/USER_STORY artefacts; a revision run "
        "creates the next VERSION of the existing ones), and transitions "
        "the workflow to AWAITING_PRODUCT_APPROVAL. Retries a bounded "
        "number of times on invalid output before failing the workflow. "
        "This is the only entry point that actually invokes the PM "
        "Agent — creating or revising a workflow does not run it "
        "automatically."
    ),
    responses={
        404: {"description": "Workflow not found"},
        409: {
            "description": (
                "Workflow is not in a state the PM Agent can run from "
                "(NEW, or PM_RUNNING following a revision request)"
            )
        },
        422: {"description": "PM Agent exhausted its retry budget without valid output"},
    },
)
def run_pm_agent(
    workflow_id: uuid.UUID,
    workflow_service: WorkflowService = Depends(get_workflow_service),
    graph_deps: GraphDeps = Depends(get_graph_deps),
    checkpointer: InMemorySaver = Depends(get_graph_checkpointer),
    artefacts: ArtefactService = Depends(get_artefact_service),
) -> PMRunResponse:
    """Run the PM Agent (a first run or a revision) through ``gtaf_factory.orchestrator.workflows.stages``."""
    try:
        result = run_pm_stage(graph_deps, checkpointer, workflow_id)
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InvalidWorkflowStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (PMGenerationFailedError, RepoOnboardingFailedError) as exc:
        # The stage has already committed the FAILED transition and audit trail.
        raise agent_failure(exc, str(exc)) from exc

    opportunity = artefacts.get_latest_version(result.opportunity_artefact_id)
    user_story = artefacts.get_latest_version(result.user_story_artefact_id)
    return PMRunResponse(
        workflow_id=workflow_id,
        current_state=str(opportunity.workflow.current_state),
        opportunity_artefact_id=opportunity.artefact_id,
        opportunity_version=opportunity.version,
        user_story_artefact_id=user_story.artefact_id,
        user_story_version=user_story.version,
        attempts=result.attempts,
        security_notes=[str(n) for n in (user_story.content or {}).get("security_notes") or []],
    )


@router.post(
    "/{workflow_id}/run-design",
    response_model=DesignRunResponse,
    summary="Run the Design Agent for this workflow",
    description=(
        "Runs the Design Agent against the workflow's current, "
        "human-approved User Story (requires workflow state "
        "APPROVED_FOR_DESIGN and a recorded human product approval — see "
        "gtaf_factory.orchestrator.design.service.DesignAgentService). Validates the "
        "output against the existing Design schema/reference validator, "
        "persists it as a new DESIGN artefact, transitions the workflow "
        "to DESIGN_COMPLETE, then runs a deterministic readiness gate "
        "(orchestrator.design.readiness) that re-verifies the stored "
        "Design against the current User Story and, on success, "
        "transitions the workflow to READY_FOR_IMPLEMENTATION. Retries "
        "a bounded number of times on invalid generation output before "
        "failing the workflow. If the readiness gate itself fails (a "
        "409), the workflow is left at DESIGN_COMPLETE rather than "
        "FAILED. Mirrors run-pm's shape/conventions: this is the only "
        "entry point that actually invokes the Design Agent — approving "
        "the product does not run it automatically (see approve-"
        "product's own docs)."
    ),
    responses={
        404: {"description": "Workflow not found"},
        409: {
            "description": (
                "Workflow is not APPROVED_FOR_DESIGN, has no human "
                "product approval, has no User Story artefact, or the "
                "post-generation readiness gate rejected the stored "
                "Design artefact (workflow remains DESIGN_COMPLETE)"
            )
        },
        422: {"description": "Design Agent exhausted its retry budget without valid output"},
    },
)
def run_design_agent(
    workflow_id: uuid.UUID,
    workflow_service: WorkflowService = Depends(get_workflow_service),
    graph_deps: GraphDeps = Depends(get_graph_deps),
    checkpointer: InMemorySaver = Depends(get_graph_checkpointer),
    artefacts: ArtefactService = Depends(get_artefact_service),
    design_readiness_service: DesignReadinessService = Depends(get_design_readiness_service),
) -> DesignRunResponse:
    """Run the Design Agent and the readiness gate (``gtaf_factory.orchestrator.workflows.stages``).

    The stage owns the graph entry, the recovery cases and the LangGraph ``goto`` quirk (why the
    readiness gate is called explicitly); this route only maps its exceptions to HTTP. Approving
    the product still does not run Design: they remain two explicit calls.

    ``content``/``markdown`` are re-derived from the persisted ``design``/``story`` artefacts
    rather than threaded back through graph state, which carries ids only.
    """
    try:
        stage = run_design_stage(graph_deps, checkpointer, workflow_id)
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DesignWorkflowError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DesignReadinessCheckFailedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DesignGenerationFailedError as exc:
        raise agent_failure(exc, str(exc)) from exc
    design_artefact_id, attempts = stage.design_artefact_id, stage.attempts

    design = artefacts.get_latest_version(design_artefact_id)
    story_ref = next(
        (a for a in artefacts.get_for_workflow(workflow_id) if a.type == ArtefactType.USER_STORY),
        None,
    )
    story = artefacts.get_latest_version(story_ref.artefact_id) if story_ref is not None else None
    markdown = render_design_markdown(
        design.content,
        story=story.content if story is not None else None,
        artefact_version=design.version,
    )
    return DesignRunResponse(
        workflow_id=workflow_id,
        current_state=str(design.workflow.current_state),
        design_artefact_id=design.artefact_id,
        design_version=design.version,
        attempts=attempts,
        content=design.content,
        markdown=markdown,
    )


@router.post(
    "/{workflow_id}/resolve-intervention",
    response_model=ResolveInterventionResponse,
    summary="Resolve a workflow waiting for human intervention",
    description=(
        "Human-only. Requires an X-Actor-Id header identifying the human; AI agents and the "
        "orchestrator cannot use this path. The workflow must be in "
        "HUMAN_INTERVENTION_REQUIRED (the correction loop hit its iteration limit, or the "
        "Reviewer asked for a human). decision is one of: grant_additional_iterations "
        "(additional_iterations from 1 up to review_loop.max_granted_iterations, default 2: "
        "raises this workflow's allowed engineering runs and sends it to CHANGES_REQUIRED so "
        "the next engineering run can start; the global policy is untouched), cancel "
        "(CANCELLED) or mark_failed (FAILED). Records an Approval (identity, timestamp, "
        "decision, comment) and audit events."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        403: {"description": "The actor is not a human"},
        404: {"description": "Workflow not found"},
        409: {"description": "Workflow is not in HUMAN_INTERVENTION_REQUIRED"},
        422: {"description": "Malformed decision (e.g. iterations outside 1..ceiling)"},
    },
)
def resolve_intervention(
    workflow_id: uuid.UUID,
    payload: ResolveInterventionRequest,
    actor_id: str = Depends(get_human_decider),
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ResolveInterventionResponse:
    try:
        result = service.resolve_intervention(
            workflow_id,
            decision=InterventionDecision(payload.decision),
            resolved_by=actor_id,
            comment=payload.comment,
            additional_iterations=payload.additional_iterations,
            policy=engine,
        )
        detail = service.get_workflow(workflow_id, policy=engine)
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InterventionNotAllowedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InvalidInterventionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    service.commit()
    limit = detail.iteration_limit
    assert limit is not None
    return ResolveInterventionResponse(
        workflow_id=result.workflow.workflow_id,
        current_state=str(result.workflow.current_state),
        decision=result.decision.value,
        approval_id=result.approval.approval_id,
        resolved_by=result.approval.approved_by,
        resolved_at=result.approval.timestamp,
        granted_iterations=result.granted,
        iteration_limit=IterationLimitInfo(
            iteration_count=limit.iteration_count,
            max_engineering_iterations=limit.max_engineering_iterations,
            granted_iterations=limit.granted_iterations,
            allowed_iterations=limit.allowed_iterations,
            limit_reached=limit.limit_reached,
        ),
    )


@router.post(
    "/{workflow_id}/resume",
    response_model=ResumeResponse,
    summary="Resume an interrupted workflow from its latest checkpoint",
    description=(
        "Loads the workflow's latest VALID checkpoint and confirms it is "
        "safe to continue from there. Does NOT restart the workflow from "
        "NEW and does NOT regenerate already-persisted artefacts. Fails "
        "with 409 if the workflow is already terminal (FAILED, "
        "CANCELLED, DRAFT_MR_CREATED, AWAITING_HUMAN_REVIEW, "
        "PRODUCT_REJECTED) or has no resumable checkpoint. A workflow in "
        "HUMAN_INTERVENTION_REQUIRED is also refused (409): it leaves that "
        "state only through POST /workflows/{id}/resolve-intervention."
    ),
    responses={
        404: {"description": "Workflow not found"},
        409: {"description": ("Workflow is in a terminal state, or has no resumable checkpoint")},
    },
)
def resume_workflow(
    workflow_id: uuid.UUID,
    service: WorkflowService = Depends(get_workflow_service),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ResumeResponse:
    try:
        detail = service.resume_workflow(workflow_id, policy=engine)
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except NoResumableCheckpointError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    service.commit()
    assert detail.latest_checkpoint is not None
    return ResumeResponse(
        workflow_id=detail.workflow.workflow_id,
        current_state=str(detail.workflow.current_state),
        resumed_from_checkpoint_id=detail.latest_checkpoint.checkpoint_id,
        artefact_count=len(detail.artefact_refs),
    )


@router.get(
    "/{workflow_id}/audit",
    response_model=AuditHistoryResponse,
    summary="Inspect a workflow's audit history",
    description=(
        "Returns the full chronological AuditEvent trail for a workflow "
        "(creation, state transitions, approvals/rejections, checkpoint "
        "creation, resume events, failures)."
    ),
    responses={404: {"description": "Workflow not found"}},
)
def get_audit_history(
    workflow_id: uuid.UUID, service: WorkflowService = Depends(get_workflow_service)
) -> AuditHistoryResponse:
    try:
        events = service.get_audit_history(workflow_id)
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return AuditHistoryResponse(
        workflow_id=workflow_id,
        events=[
            AuditEventResponse(
                event_id=e.event_id,
                workflow_id=e.workflow_id,
                event_type=str(e.event_type),
                actor_type=str(e.actor_type),
                actor_id=e.actor_id,
                metadata=e.event_metadata,
                timestamp=e.timestamp,
            )
            for e in events
        ],
    )


def _run_or_map_errors(action, service: WorkflowService):
    """Run a service action, mapping domain exceptions to HTTP errors, and commit on success.

    Shared by approve/reject since both need identical error mapping
    (404 for missing workflow, 409 for an invalid current-state
    transition) and both must commit their single unit-of-work
    (transition + Approval row + audit event + checkpoint) atomically.
    """
    try:
        result = action()
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    service.commit()
    return result


# ----- the Draft MR after it is opened (docs: F01) -------------------------------------------


def _mr_status(db: Session, workflow_id: uuid.UUID) -> MrStatusResponse:
    from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService

    service = MrLifecycleService(db, lambda _wid: None)  # type: ignore[arg-type,return-value]
    state = service.sync_state(workflow_id)
    threads = [
        MrThreadInfo(
            discussion_id=t.discussion_id,
            author=t.author,
            file_path=t.file_path,
            line=t.line,
            body=t.body,
            status=t.status,
            resolved=t.resolved,
            round=t.round,
            addressed_sha=t.addressed_sha,
        )
        for t in service.threads(workflow_id)
    ]
    if state is None:
        return MrStatusResponse(workflow_id=workflow_id, synced=False, threads=threads)
    return MrStatusResponse(
        workflow_id=workflow_id,
        synced=True,
        mr_iid=state.mr_iid,
        mr_state=state.mr_state,
        pipeline_status=state.pipeline_status,
        last_synced_at=state.last_synced_at,
        last_error=state.last_error,
        revision_rounds=int(state.revision_rounds or 0),
        pending_commits=len(state.pending_adoption or []),
        diverged=bool(state.diverged),
        revise_requested_by=(
            str(state.pending_revise.get("author")) if state.pending_revise else None
        ),
        threads=threads,
    )


@router.get(
    "/{workflow_id}/mr-threads",
    response_model=MrStatusResponse,
    summary="What the last sync stored about the workflow's Draft MR",
    responses={404: {"description": "Workflow not found"}},
)
def get_mr_threads(workflow_id: uuid.UUID, db: Session = Depends(get_db)) -> MrStatusResponse:
    if db.get(Workflow, workflow_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="workflow not found")
    return _mr_status(db, workflow_id)


@router.post(
    "/{workflow_id}/sync-mr",
    response_model=SyncMrResponse,
    summary="Read the Draft MR from GitLab (read-only) and store what changed",
    description=(
        "Reads the merge request state, review threads of people with Developer access or more, "
        "and commits pushed to the branch. A merged or closed MR ends the workflow "
        "(MR_MERGED / MR_CLOSED) and records the outcome. Never changes code, resolves a thread, "
        "approves or merges."
    ),
    responses={404: {"description": "Workflow not found"}},
)
def sync_mr(workflow_id: uuid.UUID, db: Session = Depends(get_db)) -> SyncMrResponse:
    from gtaf_factory.orchestrator.merge_request.gitlab_factory import gitlab_provider
    from gtaf_factory.orchestrator.merge_request.lifecycle import MrLifecycleService

    if db.get(Workflow, workflow_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="workflow not found")
    (result,) = MrLifecycleService(db, gitlab_provider(db)).sync_all([workflow_id])
    return SyncMrResponse(
        outcome=result.outcome.value, detail=result.detail, status=_mr_status(db, workflow_id)
    )


@router.post(
    "/{workflow_id}/address-mr-comments",
    response_model=AddressMrCommentsResponse,
    summary="Ask the factory to answer the review comments on the Draft MR",
    description=(
        "Human-only (X-Actor-Id). The workflow must be AWAITING_HUMAN_REVIEW and its MR must have "
        "been synced. Stores the open review threads as the engineer's input, records the request "
        "as an approval, gives the round a fresh engineering budget and moves the workflow to "
        "CHANGES_REQUIRED; the engineering step then continues on the same branch. Commits people "
        "pushed to the branch are built on only with adopt_commits=true."
    ),
    responses={
        403: {"description": "The actor is not a human"},
        404: {"description": "Workflow not found"},
        409: {"description": "Not waiting for review, not synced, no open comments, a limit"},
    },
)
def address_mr_comments(
    workflow_id: uuid.UUID,
    payload: AddressMrCommentsRequest,
    actor_id: str = Depends(get_human_decider),
    db: Session = Depends(get_db),
) -> AddressMrCommentsResponse:
    from gtaf_factory.orchestrator.workflows.mr_revision import request_mr_revision

    try:
        result = request_mr_revision(
            db,
            workflow_id,
            requested_by=actor_id,
            trigger="api",
            thread_ids=payload.thread_ids,
            adopt_commits=payload.adopt_commits,
            comment=payload.comment,
        )
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InterventionNotAllowedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    db.commit()
    return AddressMrCommentsResponse(
        workflow_id=workflow_id,
        current_state=str(result.workflow.current_state),
        revision_round=result.revision_round,
        thread_ids=list(result.thread_ids),
        approval_id=result.approval.approval_id,
        granted_iterations=result.granted,
        adopted_head_sha=result.adopted_head_sha,
    )


# ----- risky change sets (red-team fixes: engineering.risky_changes) ----------------------------


@router.get(
    "/{workflow_id}/change-set",
    response_model=PendingChangeSetResponse,
    summary="The risky change set a workflow waits on",
    description=(
        "For a workflow in AWAITING_CHANGE_APPROVAL: the engineering run's commit, branch and "
        "what needs a person (deleted tests or many files, install scripts, dependencies, build "
        "files). 409 when the workflow is not waiting on a change set."
    ),
)
def get_change_set(
    workflow_id: uuid.UUID, db: Session = Depends(get_db)
) -> PendingChangeSetResponse:
    pending = pending_change_set(db, workflow_id)
    if pending is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the workflow is not waiting for a change-set decision",
        )
    return PendingChangeSetResponse(
        workflow_id=pending.workflow_id,
        run_artefact_id=pending.run_artefact_id,
        iteration=pending.iteration,
        commit_sha=pending.commit_sha,
        branch=pending.branch,
        items=[ChangeSetItem(**item) for item in pending.items],
    )


def _decide_change_set(
    workflow_id: uuid.UUID,
    decision: ChangeSetDecision,
    payload: ChangeSetDecisionRequest,
    actor_id: str,
    db: Session,
    engine: PolicyEngine,
) -> ChangeSetDecisionResponse:
    try:
        result = ChangeSetService(db, policy=engine).decide(
            workflow_id, decision=decision, decided_by=actor_id, comment=payload.comment
        )
    except WorkflowNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InterventionNotAllowedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InvalidWorkflowOperationError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return ChangeSetDecisionResponse(
        workflow_id=result.workflow.workflow_id,
        current_state=str(result.workflow.current_state),
        decision=result.decision.value,
        approval_id=result.approval.approval_id,
        decided_by=result.approval.approved_by,
        decided_at=result.approval.timestamp,
    )


@router.post(
    "/{workflow_id}/approve-change-set",
    response_model=ChangeSetDecisionResponse,
    summary="Approve a risky change set so CI runs on it",
    description=(
        "Human-only (X-Actor-Id). The workflow must be in AWAITING_CHANGE_APPROVAL; it moves to "
        "CI_RUNNING. Records a CHANGE_SET_APPROVAL bound to the run's commit."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        403: {"description": "The actor is not a human"},
        404: {"description": "Workflow not found"},
        409: {"description": "Workflow is not in AWAITING_CHANGE_APPROVAL"},
    },
)
def approve_change_set(
    workflow_id: uuid.UUID,
    payload: ChangeSetDecisionRequest,
    actor_id: str = Depends(get_human_decider),
    db: Session = Depends(get_db),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ChangeSetDecisionResponse:
    return _decide_change_set(workflow_id, ChangeSetDecision.APPROVE, payload, actor_id, db, engine)


@router.post(
    "/{workflow_id}/reject-change-set",
    response_model=ChangeSetDecisionResponse,
    summary="Reject a risky change set and send it back to engineering",
    description=(
        "Human-only (X-Actor-Id). A comment is required: it is the next engineering run's "
        "feedback. The workflow moves to CHANGES_REQUIRED and the rejected run counts as an "
        "iteration."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        403: {"description": "The actor is not a human"},
        404: {"description": "Workflow not found"},
        409: {"description": "Not in AWAITING_CHANGE_APPROVAL, or no comment"},
    },
)
def reject_change_set(
    workflow_id: uuid.UUID,
    payload: ChangeSetDecisionRequest,
    actor_id: str = Depends(get_human_decider),
    db: Session = Depends(get_db),
    engine: PolicyEngine = Depends(get_policy_engine),
) -> ChangeSetDecisionResponse:
    return _decide_change_set(workflow_id, ChangeSetDecision.REJECT, payload, actor_id, db, engine)


# ----- per-workflow cost cap (red-team fixes: orchestrator.costs.cap) ----------------------------


@router.post(
    "/{workflow_id}/grant-budget",
    response_model=CostGrantResponse,
    summary="Add money on top of a workflow's cost cap",
    description=(
        "Human-only (X-Actor-Id). A workflow that reached WORKFLOW_COST_CAP_USD pauses at its "
        "stage; this adds amount_usd (at most 100 per grant) to its cap and records a COST_GRANT "
        "approval. Resume the workflow afterwards."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        403: {"description": "The actor is not a human"},
        404: {"description": "Workflow not found"},
    },
)
def grant_budget(
    workflow_id: uuid.UUID,
    payload: CostGrantRequest,
    actor_id: str = Depends(get_human_decider),
    db: Session = Depends(get_db),
) -> CostGrantResponse:
    if not is_human_actor_id(actor_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not a human actor")
    try:
        approval = cost_cap.grant(
            db,
            workflow_id,
            amount_usd=payload.amount_usd,
            granted_by=actor_id,
            comment=payload.comment or "",
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    now = cost_cap.status(db, workflow_id)
    return CostGrantResponse(
        workflow_id=workflow_id,
        approval_id=approval.approval_id,
        granted_by=approval.approved_by,
        amount_usd=payload.amount_usd,
        spent_usd=round(now.spent_usd, 6),
        cap_usd=now.cap_usd,
    )
