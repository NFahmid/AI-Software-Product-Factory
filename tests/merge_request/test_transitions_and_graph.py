"""The workflow transitions around the Draft MR, and the graph node and routing.

The two transitions ``REVIEW_PASSED -> DRAFT_MR_CREATED -> AWAITING_HUMAN_REVIEW`` were already in
the transition table; these tests pin them and the rejection of everything around them.
"""

from __future__ import annotations

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.graph.build import build_delivery_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.nodes import route_after_review, route_after_review_to_mr
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from gtaf_factory.orchestrator.state_machine.transitions import ALLOWED_TRANSITIONS
from tests.escalation.support import machine, make_workflow
from tests.merge_request.support import make_service, review_world

S = WorkflowState


# ----- transitions -------------------------------------------------------------------------------


def test_the_draft_mr_transitions_are_in_the_table():
    assert S.DRAFT_MR_CREATED in ALLOWED_TRANSITIONS[S.REVIEW_PASSED]
    assert S.AWAITING_HUMAN_REVIEW in ALLOWED_TRANSITIONS[S.DRAFT_MR_CREATED]
    # people decide from here: a revision round, or the MR was merged or closed on GitLab
    assert ALLOWED_TRANSITIONS[S.AWAITING_HUMAN_REVIEW] == frozenset(
        {S.CHANGES_REQUIRED, S.MR_MERGED, S.MR_CLOSED}
    )
    assert ALLOWED_TRANSITIONS[S.MR_MERGED] == ALLOWED_TRANSITIONS[S.MR_CLOSED] == frozenset()


def test_the_valid_path_succeeds(db):
    workflow = make_workflow(db, S.REVIEW_PASSED)
    m = machine(db)

    m.transition(db, workflow, S.DRAFT_MR_CREATED)
    m.transition(db, workflow, S.AWAITING_HUMAN_REVIEW)

    assert workflow.current_state is S.AWAITING_HUMAN_REVIEW


def test_every_other_move_is_rejected_and_changes_nothing(db):
    for start, target in [
        (S.REVIEW_PASSED, S.AWAITING_HUMAN_REVIEW),  # skipping DRAFT_MR_CREATED
        (S.DRAFT_MR_CREATED, S.REVIEW_PASSED),  # going back
        (S.AWAITING_HUMAN_REVIEW, S.CANCELLED),  # nothing leaves the end state
        (S.CHANGES_REQUIRED, S.DRAFT_MR_CREATED),
        (S.REVIEW_RUNNING, S.DRAFT_MR_CREATED),
        (S.FAILED, S.DRAFT_MR_CREATED),
    ]:
        workflow = make_workflow(db, start)

        with pytest.raises(InvalidWorkflowTransitionError):
            machine(db).transition(db, workflow, target)

        assert workflow.current_state is start


@pytest.mark.parametrize("start", [S.REVIEW_PASSED, S.DRAFT_MR_CREATED])
def test_a_human_can_still_cancel_before_the_mr_is_with_a_reviewer(db, start):
    workflow = make_workflow(db, start)

    machine(db).transition(db, workflow, S.CANCELLED)

    assert workflow.current_state is S.CANCELLED


# ----- routing ----------------------------------------------------------------------------------


def test_only_a_passed_review_reaches_the_mr_step():
    for outcome, expected in [
        ("passed", "merge_request"),
        ("changes_required", "engineering"),
        ("escalated", "__end__"),
        (None, "__end__"),
    ]:
        state = {"review_outcome": outcome} if outcome else {}

        assert route_after_review_to_mr(state) == expected  # type: ignore[arg-type]


def test_without_an_mr_service_a_passed_review_still_ends_the_loop():
    assert route_after_review({"review_outcome": "passed"}) == "__end__"  # type: ignore[arg-type]


def edges(graph) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in graph.get_graph().edges}


class _Step:
    def run(self, workflow_id):  # pragma: no cover - never reached in the wiring tests
        raise AssertionError


def _deps(**kwargs) -> GraphDeps:
    return GraphDeps(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        **kwargs,
    )


def test_the_graph_has_the_mr_node_only_when_the_service_is_given():
    plain = build_delivery_graph(
        _deps(review_step_service=_Step()),  # type: ignore[arg-type]
        InMemorySaver(),
        start="review",
    )
    with_mr = build_delivery_graph(
        _deps(review_step_service=_Step(), merge_request_service=_Step()),  # type: ignore[arg-type]
        InMemorySaver(),
        start="review",
    )

    assert "run_merge_request" not in plain.get_graph().nodes
    assert ("run_review", "run_merge_request") in edges(with_mr)
    assert ("run_merge_request", "__end__") in edges(with_mr)
    # the only way into the MR step is from a review
    assert {s for s, t in edges(with_mr) if t == "run_merge_request"} == {"run_review"}


def test_the_mr_step_can_be_entered_alone_and_needs_its_service():
    with pytest.raises(ValueError, match="merge_request_service"):
        build_delivery_graph(_deps(), InMemorySaver(), start="merge_request")


# ----- the node, end to end ---------------------------------------------------------------------


def test_the_node_turns_a_review_passed_workflow_into_a_draft_mr_awaiting_a_human(db):
    world = review_world(db)
    service, gitlab = make_service(db)
    graph = build_delivery_graph(
        _deps(merge_request_service=service), InMemorySaver(), start="merge_request"
    )
    config = run_config(str(world.workflow_id))

    final = graph.invoke({"workflow_id": str(world.workflow_id)}, config)

    assert final["merge_request_outcome"] == "created"
    assert final["merge_request_iid"] == 7 and final["merge_request_retryable"] is False
    db.refresh(world.workflow)
    assert world.workflow.current_state is S.AWAITING_HUMAN_REVIEW
    assert len(gitlab.create_calls) == 1


def test_a_failure_ends_the_run_with_the_category_and_keeps_the_state(db):
    from gtaf_factory.integrations.gitlab import NetworkError

    world = review_world(db)
    gitlab = __import__("tests.merge_request.support", fromlist=["MockGitLab"]).MockGitLab()
    gitlab.fail["create"] = [NetworkError("down")]
    service, _ = make_service(db, gitlab)
    graph = build_delivery_graph(
        _deps(merge_request_service=service), InMemorySaver(), start="merge_request"
    )

    final = graph.invoke(
        {"workflow_id": str(world.workflow_id)}, run_config(str(world.workflow_id))
    )

    assert final["merge_request_outcome"] == "failed"
    assert final["merge_request_error_category"] == "NETWORK_ERROR"
    assert final["merge_request_retryable"] is True
    db.refresh(world.workflow)
    assert world.workflow.current_state is S.REVIEW_PASSED
