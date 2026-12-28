"""Graph construction: nodes, edges, and compilation.

By default builds the planning graph (PM -> human approval -> Design ->
deterministic readiness gate; no Engineering/CI/Reviewer/GitLab/Docker/
OpenCode — ``with_delivery=True`` adds those):

::

    START -> run_pm -> await_product_approval (interrupt)
      --approve--> run_design -> check_design_ready -> END
                     (workflow ends READY_FOR_IMPLEMENTATION)
      --reject-->  END                  (workflow ends PRODUCT_REJECTED)
      --revise-->  run_pm               (loop back; PM_RUNNING again)
      --cancel-->  END                  (workflow ends CANCELLED)

The graph run ends at ``READY_FOR_IMPLEMENTATION`` after ``run_design``
succeeds and ``check_design_ready`` (a deterministic, LLM-free pass over
the already-persisted Design artefact — see
``gtaf_factory.orchestrator.design.readiness``) confirms it's still valid against the
current User Story. A readiness-gate failure propagates uncaught out of
``check_design_ready`` exactly like a ``DesignGenerationFailedError``
does from ``run_design`` today, leaving the workflow at
``DESIGN_COMPLETE`` (no ``DESIGN_COMPLETE -> FAILED`` edge exists, and
none is added here — see ``gtaf_factory.orchestrator.design.readiness``'s module
docstring for why that's the approved behaviour).

No global singleton: ``build_graph`` takes a fresh ``GraphDeps`` and a
checkpointer per call, so every caller (an API route, a test) controls
its own graph instance and its own checkpointer lifetime.
"""

from typing import Literal

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.nodes import (
    await_product_approval,
    make_check_design_ready_node,
    make_run_ci_node,
    make_run_design_node,
    make_run_engineering_node,
    make_run_merge_request_node,
    make_run_pm_node,
    make_run_review_node,
    route_after_approval,
    route_after_ci,
    route_after_engineering,
    route_after_review,
    route_after_review_to_mr,
)
from gtaf_factory.orchestrator.graph.state import WorkflowGraphState


def build_graph(
    deps: GraphDeps, checkpointer: BaseCheckpointSaver, *, with_delivery: bool = False
) -> CompiledStateGraph:
    """Construct and compile the workflow graph for one run.

    By default the planning graph, which ends at ``READY_FOR_IMPLEMENTATION``. With
    ``with_delivery=True`` the graph continues into the Engineering <-> CI <-> Review
    correction loop, see ``_add_delivery_loop``; ``deps`` then needs the
    engineering, CI and review step services.

    ``checkpointer`` is supplied by the caller (dependency injection) —
    see ``gtaf_factory.orchestrator.graph.checkpointer`` for the app's in-memory
    default. Passing the same checkpointer instance across calls sharing
    a ``thread_id`` (== ``workflow_id``, see ``run_config``) is what makes
    pause/resume and crash/resume work; a fresh checkpointer has no memory
    of prior runs, matching decision #2 (durability deferred, in-memory
    only).
    """
    builder = StateGraph(WorkflowGraphState)

    builder.add_node("run_pm", make_run_pm_node(deps))
    builder.add_node("await_product_approval", await_product_approval)
    builder.add_node("run_design", make_run_design_node(deps))
    builder.add_node("check_design_ready", make_check_design_ready_node(deps))

    builder.add_edge(START, "run_pm")
    builder.add_edge("run_pm", "await_product_approval")
    builder.add_conditional_edges(
        "await_product_approval",
        route_after_approval,
        {"run_design": "run_design", "run_pm": "run_pm", "__end__": END},
    )
    builder.add_edge("run_design", "check_design_ready")
    if with_delivery:
        _add_delivery_loop(builder, deps)
        builder.add_edge("check_design_ready", "run_engineering")
    else:
        builder.add_edge("check_design_ready", END)

    return builder.compile(checkpointer=checkpointer)


def _add_delivery_loop(
    builder: StateGraph, deps: GraphDeps, *, required: tuple[str, ...] | None = None
) -> None:
    """Engineering -> CI -> Review, and back to Engineering while the review asks for changes.

    ::

        check_design_ready -> run_engineering --completed--> run_ci
        run_ci --passed-----------------------> run_review
               --blocked_correctable----------> run_engineering   (CI feedback)
               --otherwise--------------------> END               (FAILED)
        run_review --changes_required---------> run_engineering   (review feedback)
                   --passed-------------------> run_merge_request, when
                                                                GraphDeps.merge_request_service is
                                                                given; else END
                                                                (REVIEW_PASSED)
                   --otherwise----------------> END               (HUMAN_INTERVENTION_REQUIRED,
                                                                      FAILED, or stalled: resumable)
        run_engineering --otherwise-----------> END               (FAILED, or escalated: the limit)
        run_merge_request --------------------> END               (AWAITING_HUMAN_REVIEW, or a
                                                                  failure, REVIEW_PASSED kept)

    Every way back to review goes through CI (there is no edge from engineering to review), and
    the loop is bounded by the iteration limit, a rule of the state machine
    (``gtaf_factory.orchestrator.state_machine.intervention``): when it is reached the engineering step
    escalates the workflow to a human instead of starting another run.
    """
    services = {
        "engineering_step_service": deps.engineering_step_service,
        "ci_step_service": deps.ci_step_service,
        "review_step_service": deps.review_step_service,
    }
    wanted = required if required is not None else tuple(services)
    missing = [name for name in wanted if name in services and services[name] is None]
    if "merge_request_service" in wanted and deps.merge_request_service is None:
        missing.append("merge_request_service")
    if missing:
        raise ValueError(f"the delivery graph needs GraphDeps.{', GraphDeps.'.join(missing)}")
    with_merge_request = deps.merge_request_service is not None
    builder.add_node("run_engineering", make_run_engineering_node(deps))
    builder.add_node("run_ci", make_run_ci_node(deps))
    builder.add_node("run_review", make_run_review_node(deps))
    builder.add_conditional_edges(
        "run_engineering",
        route_after_engineering,
        {"run_ci": "run_ci", "__end__": END},
    )
    builder.add_conditional_edges(
        "run_ci",
        route_after_ci,
        {"review": "run_review", "engineering": "run_engineering", "__end__": END},
    )
    if with_merge_request:
        builder.add_node("run_merge_request", make_run_merge_request_node(deps))
        builder.add_conditional_edges(
            "run_review",
            route_after_review_to_mr,
            {
                "engineering": "run_engineering",
                "merge_request": "run_merge_request",
                "__end__": END,
            },
        )
        builder.add_edge("run_merge_request", END)
    else:
        builder.add_conditional_edges(
            "run_review",
            route_after_review,
            {"engineering": "run_engineering", "__end__": END},
        )


_SERVICE_OF_STEP = {
    "engineering": "engineering_step_service",
    "ci": "ci_step_service",
    "review": "review_step_service",
    "merge_request": "merge_request_service",
}


def build_delivery_graph(
    deps: GraphDeps,
    checkpointer: BaseCheckpointSaver,
    *,
    start: Literal["engineering", "ci", "review", "merge_request"] = "engineering",
) -> CompiledStateGraph:
    """Only the Engineering <-> CI <-> Review loop, entered at ``start``.

    For a workflow that already has its story and design: one at ``READY_FOR_IMPLEMENTATION`` or
    ``CHANGES_REQUIRED`` enters at engineering; one interrupted in ``CI_RUNNING`` or
    ``REVIEW_RUNNING`` re-enters at that step, which is safe because each step is re-entrant
    (a finished CI result or review is reused, never regenerated). Same nodes, edges and
    iteration limit as ``build_graph(..., with_delivery=True)``.
    """
    builder = StateGraph(WorkflowGraphState)
    # Only the entry step's service is needed up front. A node that is reached without its own
    # service raises at once (``deps.<service> is required``), never silently.
    _add_delivery_loop(builder, deps, required=(_SERVICE_OF_STEP[start],))
    builder.add_edge(START, f"run_{start}")
    return builder.compile(checkpointer=checkpointer)


def run_config(workflow_id: str) -> RunnableConfig:
    """The LangGraph ``RunnableConfig`` for a given workflow's graph thread.

    ``thread_id = workflow_id`` (as a string) — the single rule tying a
    graph run to the domain workflow it drives, per the approved design.

    ``RunnableConfig`` is imported from ``langchain_core`` (a transitive
    dependency LangGraph itself is built on, not a direct project
    dependency we're adding) purely for this precise type — every call
    site that needs it (``Pregel.invoke``/``get_state``) is typed against
    exactly this class.
    """
    return {"configurable": {"thread_id": workflow_id}}
