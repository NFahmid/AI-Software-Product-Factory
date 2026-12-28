"""The pure graph and its walks: versions, missing nodes, cycles, depth limits.

No database: nodes are built by hand (``tests/traceability/support.py``).
"""

from __future__ import annotations

import uuid
from datetime import timedelta

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.traceability import (
    Resolution,
    TraceGraph,
    build_chain,
    find_cycles,
    trace_downstream,
    trace_references,
    trace_upstream,
)
from tests.traceability.support import BASE_TIME, NodeFactory

T = ArtefactType


# ----- the plain chain --------------------------------------------------------------------------


def test_upstream_from_the_merge_request_reaches_every_stage_nearest_first():
    f = NodeFactory()
    n = f.basic_chain()

    result = trace_upstream(f.graph(), n["mr"].artefact_id)

    assert result is not None
    assert [h.node.type for h in result.hits][0] is T.MERGE_REQUEST
    assert {h.node.type for h in result.hits} == {
        T.MERGE_REQUEST,
        T.REVIEW_REPORT,
        T.ENGINEERING_RUN,
        T.CI_RESULT,
        T.DESIGN,
        T.USER_STORY,
        T.PRODUCT_OPPORTUNITY,
        T.RESEARCH,
    }
    assert [r.display_id for r in result.roots] == ["R-001"]
    depths = [h.depth for h in result.hits]
    assert depths == sorted(depths) and result.missing == [] and result.cycles == []


def test_downstream_from_the_research_reaches_the_merge_request():
    f = NodeFactory()
    n = f.basic_chain()

    result = trace_downstream(f.graph(), n["research"].artefact_id)

    assert result is not None
    assert result.hits[0].node.type is T.RESEARCH
    assert n["mr"].key in {h.node.key for h in result.hits}
    assert result.cycles == []


def test_a_start_that_is_not_in_the_graph_gives_none():
    f = NodeFactory()
    f.basic_chain()

    assert trace_upstream(f.graph(), uuid.uuid4()) is None
    assert trace_downstream(f.graph(), uuid.uuid4()) is None


# ----- missing nodes ----------------------------------------------------------------------------


def test_a_parent_that_does_not_exist_is_reported_and_the_walk_carries_on():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    ghost = uuid.uuid4()
    story = f.add(T.USER_STORY, parents=[ghost, research.artefact_id])

    result = trace_upstream(f.graph(), story.artefact_id)

    assert result is not None
    assert [e.parent_artefact_id for e in result.missing] == [str(ghost)]
    assert result.missing[0].resolution is Resolution.MISSING
    assert research.key in {h.node.key for h in result.hits}  # the real parent was still followed


def test_a_malformed_parent_id_is_reported_not_raised():
    f = NodeFactory()
    story = f.add(T.USER_STORY, parents=["not-a-uuid"])

    result = trace_upstream(f.graph(), story.artefact_id)

    assert result is not None
    assert [e.resolution for e in result.missing] == [Resolution.MALFORMED]


# ----- cycles ------------------------------------------------------------------------------------


def test_a_cycle_ends_the_walk_and_is_reported():
    f = NodeFactory()
    a_id, b_id = uuid.uuid4(), uuid.uuid4()
    f.add(T.USER_STORY, lineage=a_id, parents=[b_id])
    f.add(T.DESIGN, lineage=b_id, parents=[a_id])
    graph = f.graph()

    up = trace_upstream(graph, a_id)
    down = trace_downstream(graph, a_id)

    assert up is not None and down is not None  # both terminate
    assert len(up.hits) == 2 and len(down.hits) == 2
    assert len(up.cycles) == 1 and len(down.cycles) == 1
    assert {k[0] for k in up.cycles[0]} == {a_id, b_id}


def test_a_node_that_is_its_own_parent_is_a_cycle_and_terminates():
    f = NodeFactory()
    own = uuid.uuid4()
    f.add(T.USER_STORY, lineage=own, parents=[own])

    result = trace_upstream(f.graph(), own)

    assert result is not None and len(result.hits) == 1
    assert len(result.cycles) == 1


def test_a_diamond_is_not_a_cycle():
    f = NodeFactory()
    n = f.basic_chain()  # the review and the run both lead to the story: a diamond

    assert find_cycles(f.graph()) == []
    assert trace_upstream(f.graph(), n["mr"].artefact_id).cycles == []  # type: ignore[union-attr]


# ----- versions ---------------------------------------------------------------------------------


def test_the_latest_version_is_traced_by_default_and_a_named_one_on_request():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    lineage = uuid.uuid4()
    f.add(T.USER_STORY, lineage=lineage, version=1, parents=[research.artefact_id])
    f.add(T.USER_STORY, lineage=lineage, version=2, parents=[research.artefact_id])
    graph = f.graph()

    assert trace_upstream(graph, lineage).start.version == 2  # type: ignore[union-attr]
    assert trace_upstream(graph, lineage, 1).start.version == 1  # type: ignore[union-attr]
    assert trace_upstream(graph, lineage, 3) is None


def test_a_pin_decides_which_version_of_a_parent_an_edge_means():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    opp = f.add(T.PRODUCT_OPPORTUNITY, parents=[research.artefact_id])
    story_id = uuid.uuid4()
    f.add(T.USER_STORY, lineage=story_id, version=1, parents=[opp.artefact_id])
    f.add(T.USER_STORY, lineage=story_id, version=2, parents=[opp.artefact_id])
    design = f.add(
        T.DESIGN, parents=[story_id], pins={str(story_id): 1}
    )  # built on version 1 although version 2 exists

    (edge,) = f.graph().parents_of(design)

    assert (edge.parent, edge.resolution) == ((story_id, 1), Resolution.PINNED)


def test_without_a_pin_the_edge_means_the_newest_version_that_existed_at_the_time():
    f = NodeFactory()
    story_id = uuid.uuid4()
    f.add(T.USER_STORY, lineage=story_id, version=1, at=BASE_TIME)
    f.add(T.USER_STORY, lineage=story_id, version=2, at=BASE_TIME + timedelta(hours=1))
    before = f.add(T.DESIGN, parents=[story_id], at=BASE_TIME + timedelta(minutes=30))
    after = f.add(T.DESIGN, parents=[story_id], at=BASE_TIME + timedelta(hours=2))
    graph = f.graph()

    (e1,) = graph.parents_of(before)
    (e2,) = graph.parents_of(after)

    assert (e1.parent, e1.resolution) == ((story_id, 1), Resolution.TIMELINE)
    assert (e2.parent, e2.resolution) == ((story_id, 2), Resolution.TIMELINE)


def test_a_pin_to_a_version_that_is_not_stored_falls_back_and_says_so():
    f = NodeFactory()
    story_id = uuid.uuid4()
    f.add(T.USER_STORY, lineage=story_id, version=1)
    design = f.add(T.DESIGN, parents=[story_id], pins={str(story_id): 9})

    (edge,) = f.graph().parents_of(design)

    assert edge.parent == (story_id, 1) and edge.pin_version_missing


def test_downstream_of_a_specific_version_only_follows_what_was_built_on_it():
    f = NodeFactory()
    story_id = uuid.uuid4()
    f.add(T.USER_STORY, lineage=story_id, version=1)
    f.add(T.USER_STORY, lineage=story_id, version=2)
    d1 = f.add(T.DESIGN, parents=[story_id], pins={str(story_id): 1})
    d2 = f.add(T.DESIGN, parents=[story_id], pins={str(story_id): 2})
    graph = f.graph()

    only_v1 = trace_downstream(graph, story_id, 1)
    only_v2 = trace_downstream(graph, story_id, 2)
    any_version = trace_downstream(graph, story_id)

    assert {h.node.key for h in only_v1.hits} == {(story_id, 1), d1.key}  # type: ignore[union-attr]
    assert {h.node.key for h in only_v2.hits} == {(story_id, 2), d2.key}  # type: ignore[union-attr]
    assert {d1.key, d2.key} <= {h.node.key for h in any_version.hits}  # type: ignore[union-attr]


# ----- limits and walk shape ----------------------------------------------------------------------


def test_max_depth_stops_the_walk_and_says_so():
    f = NodeFactory()
    n = f.basic_chain()

    shallow = trace_upstream(f.graph(), n["mr"].artefact_id, max_depth=1)
    deep = trace_upstream(f.graph(), n["mr"].artefact_id)

    assert shallow is not None and deep is not None
    assert shallow.truncated and not deep.truncated
    assert max(h.depth for h in shallow.hits) == 1 and len(shallow.hits) < len(deep.hits)


def test_a_long_chain_is_walked_without_recursion_trouble():
    f = NodeFactory()
    previous = f.add(T.RESEARCH)
    for _ in range(3000):
        previous = f.add(T.PRODUCT_OPPORTUNITY, parents=[previous.artefact_id])

    result = trace_upstream(f.graph(), previous.artefact_id)

    assert result is not None and len(result.hits) == 3001 and not result.cycles


# ----- the ordered chain from hand-built nodes ----------------------------------------------------


def test_the_chain_groups_runs_by_iteration_in_order_and_keeps_every_version():
    f = NodeFactory()
    n = f.basic_chain()
    ci_lineage = n["ci"].artefact_id
    run2 = f.add(
        T.ENGINEERING_RUN,
        parents=[n["story"].artefact_id, n["design"].artefact_id, n["run"].artefact_id],
        iteration=2,
        facts={"commit_sha": "b" * 40},
    )
    f.add(T.CI_RESULT, lineage=ci_lineage, version=2, parents=[run2.artefact_id], iteration=2)
    f.add(T.CI_RESULT, lineage=ci_lineage, version=3, parents=[run2.artefact_id], iteration=2)

    chain = build_chain(f.graph(), f.workflow_id)

    assert [it.iteration for it in chain.iterations] == [1, 2]
    assert [v.version for v in chain.iterations[1].ci_results] == [2, 3]  # a re-run is kept
    assert [it.commit_sha for it in chain.iterations] == ["a" * 40, "b" * 40]
    refs = trace_references(chain)
    assert [r.iteration for r in refs.iterations] == [1, 2]
    assert refs.iterations[1].ci_result is not None and "v3" in refs.iterations[1].ci_result


def test_an_artefact_with_no_iteration_is_listed_not_dropped():
    f = NodeFactory()
    f.basic_chain()
    stray = f.add(T.CI_RESULT, parents=[f.nodes[4].artefact_id])  # no iteration recorded

    chain = build_chain(f.graph(), f.workflow_id)

    assert stray.key in {n.key for n in chain.other}


def test_an_empty_graph_gives_an_empty_chain():
    chain = build_chain(TraceGraph([]), uuid.uuid4())

    assert chain.ordered == [] and chain.iterations == [] and chain.merge_request is None
    assert chain.commit_sha is None
