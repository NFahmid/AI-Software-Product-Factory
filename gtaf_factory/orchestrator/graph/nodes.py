"""Thin node functions wrapping existing orchestration services.

Every node here does exactly three things: read the small IDs it needs out
of ``WorkflowGraphState``, call into the one service method that already
implements the real behaviour, and write the resulting IDs back into
state. No node persists anything itself, no node re-implements validation
or audit logic, and no node catches/reclassifies a service's domain
exceptions — they propagate out of the node uncaught (see the module
docstring on ``gtaf_factory.orchestrator.graph`` and the ``PMGenerationFailedError``/
``DesignGenerationFailedError``/``InvalidWorkflowTransitionError``
contract in the Phase 2 brief): the underlying service has already
performed the domain ``FAILED`` transition and its audit event before the
graph ever sees the exception, so the graph's only job is to not mask it.

``await_product_approval`` is the one node that pauses the graph
(``langgraph.types.interrupt``) rather than calling a service — the
decision it receives on resume comes only from a ``Command(resume=...)``
issued by the graph-resume helper in ``gtaf_factory.orchestrator.graph.resume``, which
in turn is only ever invoked from the existing approve/reject/revise/
cancel API endpoints after they have derived the human's identity from
``gtaf_factory.api.dependencies.get_human_actor_id`` and already performed the real
domain transition/Approval/audit work through ``WorkflowService``. No
LLM/agent output reaches this node's ``interrupt()`` call.
"""

import uuid

from langgraph.types import interrupt

from gtaf_factory.agents.pm.input import PMRevisionContext, ProblemStatementInput
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.costs import cap as cost_cap
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.state import VALID_APPROVAL_DECISIONS, WorkflowGraphState
from gtaf_factory.orchestrator.repo_profile.context import pm_context


class InvalidApprovalDecisionError(Exception):
    """Raised when a graph resume is attempted with an unrecognised decision.

    Never defaulted to "approve" — an unrecognised value must fail loudly
    rather than silently advance the workflow.
    """

    def __init__(self, decision: object) -> None:
        self.decision = decision
        super().__init__(
            f"Invalid approval decision: {decision!r}. "
            f"Expected one of {sorted(VALID_APPROVAL_DECISIONS)}."
        )


def make_run_pm_node(deps: GraphDeps):
    """Build the ``run_pm`` node closing over ``deps`` for one graph run."""

    def run_pm(state: WorkflowGraphState) -> WorkflowGraphState:
        workflow_id = uuid.UUID(state["workflow_id"])
        context = deps.workflow_service.get_pm_run_context(workflow_id)

        input_data = ProblemStatementInput(
            title=context.problem_title,
            description=context.problem_description,
            attachments=context.attachments,
        )
        revision: PMRevisionContext | None = None
        if context.is_revision:
            assert context.previous_opportunity_content is not None
            assert context.previous_user_story_content is not None
            revision = PMRevisionContext(
                previous_opportunity=context.previous_opportunity_content,
                previous_user_story=context.previous_user_story_content,
                revision_comment=context.revision_comment or "",
            )

        # Understand the target repository first (cached per commit) and pin that profile to the
        # workflow, so the PM Agent and every later agent work from the same facts. Without a
        # profile the workflow stops here (``RepoOnboardingFailedError``); a revision whose
        # re-profiling fails keeps the profile already pinned. No repository configured at all
        # (``repo_profile_service`` is None): PM-only use, as before.
        repo_profile = None
        if deps.repo_profile_service is not None:
            repo_profile = pm_context(deps.repo_profile_service.onboard(workflow_id))

        extra = {} if repo_profile is None else {"repo_profile": repo_profile}
        result = deps.pm_service.run(
            workflow_id,
            input_data,
            context.research_artefact_id,
            revision=revision,
            previous_opportunity_artefact_id=context.previous_opportunity_artefact_id,
            previous_user_story_artefact_id=context.previous_user_story_artefact_id,
            **extra,
        )

        return {
            "opportunity_artefact_id": str(result.opportunity_artefact.artefact_id),
            "user_story_artefact_id": str(result.user_story_artefact.artefact_id),
            "pm_attempts": result.attempts,
        }

    return run_pm


def await_product_approval(state: WorkflowGraphState) -> WorkflowGraphState:
    """Pause the graph until a human decision resumes it.

    ``interrupt()`` raises ``GraphInterrupt`` under the hood the first
    time this node runs for a given checkpoint, which LangGraph turns into
    a paused run rather than a raised exception at the caller
    (``Pregel.invoke`` returns normally with the interrupt captured in the
    resulting state). When the run is resumed with
    ``Command(resume=decision)``, execution re-enters this node and
    ``interrupt()`` returns ``decision`` instead of pausing again.

    An out-of-contract resume value (anything outside
    ``VALID_APPROVAL_DECISIONS``) is never silently treated as "approve"
    and never allowed to corrupt the paused checkpoint: rather than
    raising (which, once past a checkpointed ``interrupt()`` call, would
    permanently strand the run — LangGraph caches the failed task against
    that checkpoint tick, so a subsequent ``Command(resume=...)`` replays
    the same exception instead of re-entering the node), this calls
    ``interrupt()`` again with the invalid value surfaced, keeping the
    graph paused and resumable. In practice this path is defense-in-depth
    only: ``gtaf_factory.orchestrator.graph.resume`` is the sole caller of
    ``Command(resume=...)`` and only ever passes one of the four literal
    decision strings, each hardcoded to a specific, already-authenticated
    API endpoint — no LLM/agent output and no free-form client input ever
    reaches this function.
    """
    payload = {"type": "product_approval", "workflow_id": state["workflow_id"]}
    decision = interrupt(payload)
    while decision not in VALID_APPROVAL_DECISIONS:
        decision = interrupt({**payload, "error": f"invalid decision: {decision!r}"})
    return {"last_resume_decision": decision}


def route_after_approval(state: WorkflowGraphState) -> str:
    """Conditional edge: send the resumed run to the right next node.

    Reads ``last_resume_decision`` (written by ``await_product_approval``
    right before this routing function runs in the same super-step) rather
    than re-deriving the decision — ``await_product_approval`` has already
    validated it via ``InvalidApprovalDecisionError``, so by the time this
    function runs the value is guaranteed to be one of the four valid
    decisions.
    """
    decision = state.get("last_resume_decision")
    if decision == "approve":
        return "run_design"
    if decision == "revise":
        return "run_pm"
    # "reject" and "cancel" both simply end the graph run here — the
    # domain-level PRODUCT_REJECTED/CANCELLED transition was already
    # performed by WorkflowService before the resume was ever issued (see
    # orchestrator.graph.resume); the graph has nothing further to do.
    return "__end__"


def make_run_design_node(deps: GraphDeps):
    """Build the ``run_design`` node closing over ``deps`` for one graph run.

    Looks up the current User Story artefact through
    ``WorkflowService.get_design_run_context`` (a fresh database read)
    rather than trusting ``state["user_story_artefact_id"]`` — graph state
    is routing data, never the source of truth (see
    ``gtaf_factory.orchestrator.graph.state``'s module docstring), and this also makes
    ``run_design`` correct even if it is ever reached without having gone
    through this process's ``run_pm`` first (e.g. a future entry point, or
    recovering after the in-memory checkpointer's contents were lost — see
    ``gtaf_factory.orchestrator.graph.checkpointer``'s documented durability
    limitation): the database, not the graph, always knows the real
    current User Story.
    """

    def run_design(state: WorkflowGraphState) -> WorkflowGraphState:
        workflow_id = uuid.UUID(state["workflow_id"])
        context = deps.workflow_service.get_design_run_context(workflow_id)
        result = deps.design_service.run(workflow_id, context.user_story_artefact_id)
        return {
            "design_artefact_id": str(result.design_artefact.artefact_id),
            "design_attempts": result.attempts,
        }

    return run_design


def make_check_design_ready_node(deps: GraphDeps):
    """Build the ``check_design_ready`` node closing over ``deps`` for one graph run.

    Structurally identical to ``make_run_design_node``: reads
    ``workflow_id`` from state, calls the one service method that
    implements the real behaviour
    (``DesignReadinessService.advance_to_ready``), and writes nothing
    back into state beyond what's already there — there is no new
    artefact for this node to reference by id, only the workflow-state
    transition the service already performed.

    No exception swallowing here either: a
    ``DesignReadinessCheckFailedError`` (or any other domain exception)
    propagates out of this node uncaught, exactly like
    ``DesignGenerationFailedError`` does from ``run_design`` — the
    service has already left the workflow at ``DESIGN_COMPLETE`` (no
    ``FAILED`` transition for a gate failure, per the approved design)
    before the graph ever sees the exception.
    """

    def check_design_ready(state: WorkflowGraphState) -> WorkflowGraphState:
        workflow_id = uuid.UUID(state["workflow_id"])
        deps.design_readiness_service.advance_to_ready(workflow_id)
        return {}

    return check_design_ready


def _paused_for_cost_cap(deps: GraphDeps, workflow_id: uuid.UUID, stage: str) -> bool:
    """True when the workflow has spent its cost cap: it is paused at its stage (resumable once
    a person adds money, ``orchestrator.costs.cap``) and the node must not start its agent."""
    # The delivery-only graph has no workflow service: read through the step's own service then.
    service = {"engineering": deps.engineering_step_service, "review": deps.review_step_service}
    db = (
        deps.workflow_service.db
        if deps.workflow_service is not None
        else getattr(service.get(stage), "_db", None)
    )
    if db is None:
        return False
    try:
        cost_cap.check(db, workflow_id)
    except cost_cap.CostCapReachedError as exc:
        workflow = db.get(Workflow, workflow_id)
        if workflow is not None:
            cost_cap.pause(db, workflow, stage, exc.status)
            db.commit()
        return True
    return False


def make_run_ci_node(deps: GraphDeps):
    """Build the ``run_ci`` node: the ``CI_RUNNING`` step, closing over ``deps`` for one run.

    Same shape as the other nodes: read the workflow id from state, call the one service method
    (``CiStepService.run``, which validates, gates, routes the workflow and audits), write the
    routing data back. The workflow row, not this state, is the source of truth. Domain
    exceptions (a workflow not in ``CI_RUNNING``) propagate uncaught.

    This node is not part of the compiled graph yet: the graph ends at READY_FOR_IMPLEMENTATION
    and has no engineering node. Whoever adds one places ``run_ci`` after it and routes with
    ``route_after_ci``.
    """

    def run_ci(state: WorkflowGraphState) -> WorkflowGraphState:
        if deps.ci_step_service is None:
            raise RuntimeError("GraphDeps.ci_step_service is required by the run_ci node")
        result = deps.ci_step_service.run(uuid.UUID(state["workflow_id"]))
        return {
            "ci_gate_outcome": result.decision.outcome.value,
            "ci_result_artefact_id": result.ci_result_artefact_id,
            "ci_iteration": result.iteration,
        }

    return run_ci


def route_after_ci(state: WorkflowGraphState) -> str:
    """Conditional edge after ``run_ci``: where the gate outcome sends the run.

    ``passed`` continues to review; a correctable failure returns to Engineering; anything else
    (including a missing or unknown outcome) ends the run. The workflow itself was already moved
    (``REVIEW_RUNNING`` / ``CHANGES_REQUIRED`` / ``FAILED``) by the step; this only picks the
    next node, and it fails closed: an unrecognised outcome never reaches review.
    """
    outcome = state.get("ci_gate_outcome")
    if outcome == "passed":
        return "review"
    if outcome == "blocked_correctable":
        return "engineering"
    return "__end__"


def make_run_engineering_node(deps: GraphDeps):
    """Build the ``run_engineering`` node: one engineering iteration, closing over ``deps``.

    Same shape as ``run_ci``: read the workflow id, call the one service method
    (``EngineeringStepService.run``: picks iteration 1 or the next correction, escalates when
    the iteration limit is reached, otherwise runs the engineering step) and write the routing
    data back.
    """

    def run_engineering(state: WorkflowGraphState) -> WorkflowGraphState:
        if deps.engineering_step_service is None:
            raise RuntimeError(
                "GraphDeps.engineering_step_service is required by the run_engineering node"
            )
        workflow_id = uuid.UUID(state["workflow_id"])
        if _paused_for_cost_cap(deps, workflow_id, "engineering"):
            return {"engineering_outcome": "cost_cap"}
        result = deps.engineering_step_service.run(workflow_id)
        return {
            "engineering_outcome": result.outcome.value,
            "engineering_iteration": result.iteration,
        }

    return run_engineering


def route_after_engineering(state: WorkflowGraphState) -> str:
    """Conditional edge after ``run_engineering``: a pushed run goes to CI, never past it.

    Anything but ``completed`` (a failed run, an escalation at the limit, a missing outcome) ends
    the run; the step already moved the workflow to ``FAILED`` or
    ``HUMAN_INTERVENTION_REQUIRED``. Fails closed.
    """
    return "run_ci" if state.get("engineering_outcome") == "completed" else "__end__"


def make_run_review_node(deps: GraphDeps):
    """Build the ``run_review`` node: the ``REVIEW_RUNNING`` step, closing over ``deps``.

    Same shape as ``run_ci``: read the workflow id, call the one service method
    (``ReviewStepService.run``: reviews, or reuses the stored review of this engineering run,
    routes the workflow and audits), write the routing data back.
    """

    def run_review(state: WorkflowGraphState) -> WorkflowGraphState:
        if deps.review_step_service is None:
            raise RuntimeError("GraphDeps.review_step_service is required by the run_review node")
        workflow_id = uuid.UUID(state["workflow_id"])
        if _paused_for_cost_cap(deps, workflow_id, "review"):
            return {"review_outcome": "cost_cap"}
        result = deps.review_step_service.run(workflow_id)
        return {
            "review_outcome": result.outcome.value,
            "review_decision": result.decision,
            "review_artefact_id": result.review_artefact_id,
        }

    return run_review


def route_after_review(state: WorkflowGraphState) -> str:
    """Conditional edge after ``run_review``: only ``changes_required`` goes round again.

    ``passed`` ends the loop at ``REVIEW_PASSED`` (the Draft MR step follows); a failure, the
    Reviewer's own ``failed`` decision (escalated to a human) and a stalled (retries exhausted,
    still resumable) review end it too. Fails closed: an unknown outcome never loops.
    """
    return "engineering" if state.get("review_outcome") == "changes_required" else "__end__"


def make_run_merge_request_node(deps: GraphDeps):
    """Build the ``run_merge_request`` node: the Draft MR step, closing over ``deps``.

    Same shape as ``run_review``: read the workflow id, call the one service method
    (``DraftMergeRequestService.run``: checks the gate, creates or finds the Draft MR, records
    it and moves the workflow to ``AWAITING_HUMAN_REVIEW``) and write the result back. A failure
    comes back as outcome ``failed`` with its category: the service has already audited it and
    left the workflow in ``REVIEW_PASSED``, so the run simply ends and can be retried.
    """

    def run_merge_request(state: WorkflowGraphState) -> WorkflowGraphState:
        if deps.merge_request_service is None:
            raise RuntimeError(
                "GraphDeps.merge_request_service is required by the run_merge_request node"
            )
        result = deps.merge_request_service.run(uuid.UUID(state["workflow_id"]))
        return {
            "merge_request_outcome": result.outcome.value,
            "merge_request_artefact_id": result.artefact_id,
            "merge_request_iid": result.iid,
            "merge_request_error_category": result.error_category,
            "merge_request_retryable": result.retryable,
        }

    return run_merge_request


def route_after_review_to_mr(state: WorkflowGraphState) -> str:
    """``route_after_review`` for a graph that creates the Draft MR: ``passed`` continues to it.

    ``changes_required`` still goes round again; a failure, an escalation and a stalled review
    still end the run. Fails closed: an unknown outcome never reaches the MR step.
    """
    outcome = state.get("review_outcome")
    if outcome == "changes_required":
        return "engineering"
    return "merge_request" if outcome == "passed" else "__end__"


__all__ = [
    "InvalidApprovalDecisionError",
    "await_product_approval",
    "make_check_design_ready_node",
    "make_run_ci_node",
    "make_run_engineering_node",
    "make_run_review_node",
    "make_run_merge_request_node",
    "make_run_design_node",
    "make_run_pm_node",
    "route_after_approval",
    "route_after_ci",
    "route_after_engineering",
    "route_after_review",
    "route_after_review_to_mr",
]
