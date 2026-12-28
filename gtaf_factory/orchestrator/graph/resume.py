"""Resumes a paused graph run with a human decision, without duplicating
the existing approve/reject/revise/cancel domain methods.

Design choice (see the Phase 2 brief's approval-interrupt ambiguity):
the existing ``WorkflowService.approve_product`` / ``reject_product`` /
``request_product_revision`` / ``cancel_workflow`` methods, and the API
endpoints that call them (``api/routes/workflows.py``), are left
completely unchanged in contract and behaviour — they still perform the
real domain work (transition, ``Approval`` row, audit event, checkpoint)
exactly as before Phase 2, and every one of the 372 pre-Phase-2 tests
exercises them with no graph involved at all.

**These HTTP endpoints do not call this module.** An early version of
this design had ``approve-product`` call ``resume_graph`` to
auto-trigger ``run_design`` in the same request, but that directly
contradicts an existing, still-valid contract test
(``tests/test_pm_run_endpoint.py::test_full_happy_path_approve``) asserting ``approve-product`` alone leaves the
workflow at ``APPROVED_FOR_DESIGN`` — and every ``run-pm`` call now
starts/advances a graph thread (see ``api/routes/workflows.py``'s
``run_pm_agent``), so "a graph run is paused for this workflow" is true
for essentially every workflow that has called ``run-pm`` at all, not a
reliable signal for "this caller wants graph-driven auto-continuation."
Approving the product and running Design remain two explicit HTTP calls
(``approve-product`` then ``run-design``), exactly like ``request-
product-revision``/``run-pm`` already are two explicit calls — this
keeps the graph strictly additive and every pre-Phase-2 test unaffected.

This module (``resume_graph``/``is_awaiting_approval``) is instead a
directly usable, directly tested capability for a genuinely graph-driven
caller: given a workflow already paused at ``await_product_approval``
(reached via a fresh ``graph.invoke({"workflow_id": ...}, ...)``, e.g.
through ``run-pm``), call ``resume_graph(..., decision="approve")`` and
the graph continues into ``run_design`` in that same call — see
tests/test_graph_*.py for the full pause/resume/crash-resume coverage
this exercises directly against the compiled graph, one layer below the
HTTP routes.
"""

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command

from gtaf_factory.orchestrator.graph.build import build_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.nodes import InvalidApprovalDecisionError
from gtaf_factory.orchestrator.graph.state import VALID_APPROVAL_DECISIONS, ApprovalDecisionValue


def has_started(compiled_graph: CompiledStateGraph, workflow_id: str) -> bool:
    """Return whether this workflow's graph thread has ever completed a super-step.

    A thread with no prior checkpoint at all has ``StateSnapshot.values``
    as an empty dict. This distinction matters for
    ``Command(goto=...)``-based entry points (``run-design``'s route):
    confirmed empirically against langgraph==1.2.12 that issuing
    ``Command(goto=<node>)`` against a thread that has *never* run
    anything races the graph's own implicit ``START`` edge against the
    explicit ``goto`` target in the same super-step — both dispatch as
    concurrent tasks, which (a) is an ``InvalidUpdateError`` for any
    state key both paths would write, and (b) runs two node bodies
    against the same non-thread-safe SQLAlchemy ``Session`` concurrently
    (LangGraph executes every node task on its own thread-pool worker
    thread, even for a single-task super-step). Once a thread has
    completed at least one real super-step, ``START`` is no longer
    implicitly re-entered and ``Command(goto=...)`` is safe (also
    verified empirically). Callers use this to avoid the graph entirely
    for a thread that has never run ``run_pm`` — a workflow that has
    never called ``run-pm`` can never legitimately be ``APPROVED_FOR_
    DESIGN`` anyway, so the domain-level check alone is sufficient.
    """
    snapshot = compiled_graph.get_state(run_config(workflow_id))
    return len(snapshot.values) > 0


def is_awaiting_approval(compiled_graph: CompiledStateGraph, workflow_id: str) -> bool:
    """Return whether this workflow's graph thread currently has a pending interrupt.

    Checked via ``StateSnapshot.interrupts`` rather than ``.next`` —
    confirmed empirically against the installed langgraph==1.2.12:
    ``.next`` can read back as ``()`` even immediately after a call that
    itself returned ``__interrupt__`` in its result (observed when a
    resume value fails ``await_product_approval``'s own validation and it
    calls ``interrupt()`` again within the same node invocation — see
    that node's docstring), while ``.interrupts`` reliably reflects
    whether a real pending interrupt exists.

    Also correctly ``False`` when no graph run has ever started for this
    thread — ``get_state`` on a thread with no checkpoints returns an
    empty snapshot whose ``interrupts`` is ``()`` — meaning a workflow
    driven entirely through the legacy endpoints (never having called
    ``run-pm`` through the graph) is simply reported as "not paused" and
    ``resume_graph`` below is never reached for it.
    """
    snapshot = compiled_graph.get_state(run_config(workflow_id))
    return len(snapshot.interrupts) > 0


def resume_graph(
    deps: GraphDeps,
    checkpointer: BaseCheckpointSaver,
    workflow_id: str,
    decision: ApprovalDecisionValue,
) -> dict:
    """Resume a paused graph run with a human decision.

    Callers (the approve/reject/revise/cancel API handlers) must call this
    only *after* the corresponding ``WorkflowService`` method has already
    committed the real domain transition/Approval/audit record — this
    function assumes that work is done and only drives the graph's next
    step (``run_design`` on approve; loop to ``run_pm`` on revise; end on
    reject/cancel).

    Raises ``InvalidApprovalDecisionError`` immediately, without touching
    the graph, if ``decision`` is not one of the four contractual values
    — defense in depth alongside each call site already passing a fixed
    literal (see module docstring); never reaches ``Command(resume=...)``
    with an unvalidated value.
    """
    if decision not in VALID_APPROVAL_DECISIONS:
        raise InvalidApprovalDecisionError(decision)

    graph = build_graph(deps, checkpointer)
    if not is_awaiting_approval(graph, workflow_id):
        # No paused graph run for this workflow (e.g. it was driven
        # entirely through the legacy endpoints, or the process restarted
        # and lost the in-memory checkpoint — decision #2's documented
        # limitation). Nothing to resume; the caller's domain-level work
        # is already complete and correct on its own.
        return {}

    # Out-of-band cancel while paused: if a human cancelled this workflow
    # through POST /cancel directly (not through this module) while the
    # graph was paused here, the graph's own checkpoint still shows it
    # parked at await_product_approval — LangGraph has no idea the domain
    # state moved to CANCELLED, since cancellation deliberately never
    # touches the graph (see module docstring). This is safe without any
    # extra guard here: if resume_graph is then called with "approve", the
    # only downstream node is run_design, and DesignAgentService.run's own
    # _require_approved_workflow check rejects a workflow that is not
    # APPROVED_FOR_DESIGN (raising DesignWorkflowError, uncaught) before
    # touching the LLM or persisting anything. A "reject"/"cancel"/
    # "revise" resume after an out-of-band cancel is similarly inert or
    # rejected by the corresponding service's own state guard. In short:
    # the graph does not need to know about the cancellation because the
    # services it calls already refuse to act on a workflow that is no
    # longer in the state they require.
    return graph.invoke(Command(resume=decision), config=run_config(workflow_id))
