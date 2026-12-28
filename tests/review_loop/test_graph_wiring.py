"""The shape of the graphs: what is wired where, and that the loop cannot skip CI."""

from __future__ import annotations

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from gtaf_factory.orchestrator.graph.build import build_delivery_graph, build_graph
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.nodes import (
    route_after_ci,
    route_after_engineering,
    route_after_review,
)


class _Step:
    """Stands in for a step service: graph construction never calls it."""


def deps(**services: object) -> GraphDeps:
    return GraphDeps(None, None, None, None, **services)  # type: ignore[arg-type]


def full_deps() -> GraphDeps:
    return deps(
        ci_step_service=_Step(), engineering_step_service=_Step(), review_step_service=_Step()
    )


def edges(graph) -> set[tuple[str, str]]:
    return {(e.source, e.target) for e in graph.get_graph().edges}


def nodes(graph) -> set[str]:
    return set(graph.get_graph().nodes)


def test_the_default_graph_is_unchanged_and_ends_at_ready_for_implementation() -> None:
    graph = build_graph(deps(), InMemorySaver())

    assert nodes(graph) == {
        "__start__",
        "run_pm",
        "await_product_approval",
        "run_design",
        "check_design_ready",
        "__end__",
    }
    assert ("check_design_ready", "__end__") in edges(graph)


def test_the_delivery_graph_continues_into_the_loop_after_the_design_gate() -> None:
    graph = build_graph(full_deps(), InMemorySaver(), with_delivery=True)  # type: ignore[arg-type]

    assert {"run_engineering", "run_ci", "run_review"} <= nodes(graph)
    found = edges(graph)
    assert ("check_design_ready", "run_engineering") in found
    assert ("check_design_ready", "__end__") not in found
    assert ("run_engineering", "run_ci") in found
    assert ("run_ci", "run_review") in found and ("run_ci", "run_engineering") in found
    assert ("run_review", "run_engineering") in found and ("run_review", "__end__") in found


def test_there_is_no_way_from_engineering_to_review_that_skips_ci() -> None:
    for graph in (
        build_graph(full_deps(), InMemorySaver(), with_delivery=True),  # type: ignore[arg-type]
        build_delivery_graph(full_deps(), InMemorySaver()),  # type: ignore[arg-type]
    ):
        found = edges(graph)
        assert ("run_engineering", "run_review") not in found
        assert ("run_review", "run_ci") not in found
        # every path into review comes from CI
        assert {s for s, t in found if t == "run_review"} == {"run_ci"}


@pytest.mark.parametrize(
    ("missing", "services"),
    [
        ("engineering_step_service", {"ci_step_service": 1, "review_step_service": 1}),
        ("ci_step_service", {"engineering_step_service": 1, "review_step_service": 1}),
        ("review_step_service", {"engineering_step_service": 1, "ci_step_service": 1}),
    ],
)
def test_the_delivery_graph_refuses_to_be_built_without_a_step_service(
    missing: str, services: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match=missing):
        build_graph(deps(**services), InMemorySaver(), with_delivery=True)  # type: ignore[arg-type]


def test_the_delivery_graph_can_be_entered_at_each_step() -> None:
    for start in ("engineering", "ci", "review"):
        graph = build_delivery_graph(full_deps(), InMemorySaver(), start=start)  # type: ignore[arg-type]
        assert ("__start__", f"run_{start}") in edges(graph)


def test_a_graph_entered_at_review_needs_only_the_review_service() -> None:
    build_delivery_graph(deps(review_step_service=_Step()), InMemorySaver(), start="review")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="review_step_service"):
        build_delivery_graph(deps(ci_step_service=_Step()), InMemorySaver(), start="review")  # type: ignore[arg-type]


def test_after_engineering_only_a_pushed_run_goes_on_and_only_to_ci():
    for outcome, next_node in [
        ("completed", "run_ci"),
        ("failed", "__end__"),
        ("escalated", "__end__"),
        ("exhausted", "__end__"),
        (None, "__end__"),
    ]:
        state = {"engineering_outcome": outcome} if outcome else {}

        assert route_after_engineering(state) == next_node  # type: ignore[arg-type]


def test_after_review_only_changes_required_goes_round_again():
    for outcome, next_node in [
        ("changes_required", "engineering"),
        ("passed", "__end__"),
        ("escalated", "__end__"),
        ("failed", "__end__"),
        ("stalled", "__end__"),
        ("something-new", "__end__"),
        (None, "__end__"),
    ]:
        state = {"review_outcome": outcome} if outcome else {}

        assert route_after_review(state) == next_node  # type: ignore[arg-type]


def test_after_ci_only_a_passed_gate_reaches_review() -> None:
    assert route_after_ci({"ci_gate_outcome": "passed"}) == "review"
    assert route_after_ci({"ci_gate_outcome": "blocked_correctable"}) == "engineering"
    for outcome in ("blocked_non_correctable", "unknown", None):
        state = {"ci_gate_outcome": outcome} if outcome else {}
        assert route_after_ci(state) == "__end__"  # type: ignore[arg-type]
