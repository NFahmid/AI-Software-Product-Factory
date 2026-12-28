"""A completed workflow, traced in both directions, with three loop iterations.

The workflow comes from ``tests/traceability/conftest.py``: a real run of the correction loop with
fakes (no Docker, no network, no model, GitLab mocked). Iteration 1 fails CI; iteration 2 is the
CI-triggered correction, is reviewed and sent back; iteration 3 passes and gets the Draft MR.
"""

from __future__ import annotations

import pytest

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.traceability import (
    Resolution,
    TraceabilityService,
    TraceNotFoundError,
    trace_references,
)

T = ArtefactType


def keyed(result):  # type: ignore[no-untyped-def]
    return {(n.type, n.version) for n in result.nodes}


@pytest.fixture()
def service(completed):  # type: ignore[no-untyped-def]
    return TraceabilityService(completed.db)


def lineage(completed, kind: ArtefactType):  # type: ignore[no-untyped-def]
    return completed.env.artefacts(kind)


# ----- no orphans ---------------------------------------------------------------------------


def test_no_artefact_of_the_whole_run_is_an_orphan_or_dangling(completed, service):
    assert service.validate_workflow(completed.workflow_id) == []


# ----- the chain, in order, with its iterations ---------------------------------------------


def test_the_full_chain_has_every_stage_and_three_ordered_iterations(completed, service):
    chain = service.get_full_chain(completed.workflow_id)

    assert [n.type for n in (*chain.research, *chain.opportunities)] == [
        T.RESEARCH,
        T.PRODUCT_OPPORTUNITY,
    ]
    assert chain.story is not None and chain.story.display_id == "US-001"
    assert chain.design is not None
    assert [it.iteration for it in chain.iterations] == [1, 2, 3]
    assert chain.merge_request is not None
    assert chain.merge_request.facts["mr_iid"] == 7 and chain.merge_request.display_id == "!7"
    assert chain.merge_request.facts["draft"] is True

    shas = [it.commit_sha for it in chain.iterations]
    assert all(shas) and len(set(shas)) == 3  # one commit per iteration, none overwritten
    assert chain.commit_sha == shas[-1] == chain.merge_request.facts["commit_sha"]


def test_every_iteration_keeps_its_own_run_ci_result_and_review(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    first, second, third = chain.iterations

    assert [len(it.engineering_runs) for it in chain.iterations] == [1, 1, 1]
    assert [[n.version for n in it.ci_results] for it in chain.iterations] == [[1], [2], [3]]
    assert first.ci_results[0].facts["ci_status"] == "failed"  # iteration 1 failed CI
    assert first.reviews == []  # ... so it was never reviewed
    assert [[n.version for n in it.reviews] for it in (second, third)] == [[1], [2]]
    assert second.reviews[0].facts["decision"] == "changes_required"
    assert third.reviews[0].facts["decision"] == "passed"
    assert [len(it.tasks) for it in chain.iterations] == [1, 1, 1]
    # the engineering run's logs and the CI step's full logs, both children of their artefact
    assert all(len(it.logs) == 2 for it in chain.iterations)


def test_the_ordered_list_runs_from_research_to_the_merge_request(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    types = [n.type for n in chain.ordered]

    assert types[0] is T.RESEARCH and types[-1] is T.MERGE_REQUEST
    assert types.index(T.USER_STORY) < types.index(T.DESIGN) < types.index(T.ENGINEERING_RUN)
    runs = [n for n in chain.ordered if n.type is T.ENGINEERING_RUN]
    assert [r.iteration for r in runs] == [1, 2, 3]
    assert len({n.key for n in chain.ordered}) == len(chain.ordered)  # nothing twice


# ----- upstream ---------------------------------------------------------------------------------


def test_from_the_merge_request_upstream_reaches_the_research_and_every_iteration(
    completed, service
):
    mr = lineage(completed, T.MERGE_REQUEST)[0]

    result = service.trace_upstream(mr.artefact_id)

    assert [r.type for r in result.roots] == [T.RESEARCH]
    assert result.missing == [] and result.cycles == []
    found = keyed(result)
    assert {(T.ENGINEERING_RUN, 1)} <= found  # three runs, each its own lineage
    assert sum(1 for n in result.nodes if n.type is T.ENGINEERING_RUN) == 3
    assert {(T.CI_RESULT, 1), (T.CI_RESULT, 2), (T.CI_RESULT, 3)} <= found
    assert {(T.REVIEW_REPORT, 1), (T.REVIEW_REPORT, 2)} <= found
    assert {T.USER_STORY, T.DESIGN, T.PRODUCT_OPPORTUNITY} <= {kind for kind, _ in found}
    assert result.hits[0].node.type is T.MERGE_REQUEST and result.hits[0].depth == 0
    depths = [h.depth for h in result.hits]
    assert depths == sorted(depths)  # nearest first


def test_a_ci_triggered_correction_links_back_to_the_run_and_ci_result_it_corrects(
    completed, service
):
    """The linkage gap this work closed: iteration 2 had no review behind it, so before the fix
    nothing tied it to iteration 1."""
    chain = service.get_full_chain(completed.workflow_id)
    graph = service.load_graph(completed.workflow_id)
    run1 = chain.iterations[0].engineering_runs[0]
    run2 = chain.iterations[1].engineering_runs[0]

    edges = {
        graph.node(e.parent).type: graph.node(e.parent)
        for e in graph.parents_of(run2)
        if e.parent is not None
    }

    assert edges[T.ENGINEERING_RUN].key == run1.key
    assert edges[T.CI_RESULT].version == 1  # iteration 1's CI result, not a later version
    assert chain.iterations[0].ci_results[0].key == edges[T.CI_RESULT].key


def test_a_review_triggered_correction_links_to_the_right_version_of_the_review(completed, service):
    """The review lineage has a version per iteration; the correction built on the iteration-2
    review (version 1) must not resolve to the iteration-3 review (version 2)."""
    chain = service.get_full_chain(completed.workflow_id)
    graph = service.load_graph(completed.workflow_id)
    run3 = chain.iterations[2].engineering_runs[0]

    review_edges = [
        e
        for e in graph.parents_of(run3)
        if e.parent is not None and graph.node(e.parent).type is T.REVIEW_REPORT
    ]

    assert [(e.parent[1], e.resolution) for e in review_edges] == [(1, Resolution.PINNED)]
    previous_run = [
        graph.node(e.parent)
        for e in graph.parents_of(run3)
        if e.parent is not None and graph.node(e.parent).type is T.ENGINEERING_RUN
    ]
    assert [n.iteration for n in previous_run] == [2]


def test_each_review_names_the_ci_result_version_it_judged(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    graph = service.load_graph(completed.workflow_id)

    for it in chain.iterations[1:]:
        review = it.reviews[0]
        judged = [
            graph.node(e.parent)
            for e in graph.parents_of(review)
            if e.parent is not None and graph.node(e.parent).type is T.CI_RESULT
        ]
        assert [n.key for n in judged] == [it.ci_results[0].key]


# ----- downstream -------------------------------------------------------------------------------


def test_from_the_research_downstream_reaches_every_iteration_and_the_merge_request(
    completed, service
):
    research = lineage(completed, T.RESEARCH)[0]

    result = service.trace_downstream(research.artefact_id)

    found = keyed(result)
    assert (T.MERGE_REQUEST, 1) in found
    assert sum(1 for n in result.nodes if n.type is T.ENGINEERING_RUN) == 3
    assert {(T.CI_RESULT, 1), (T.CI_RESULT, 2), (T.CI_RESULT, 3)} <= found
    assert {(T.REVIEW_REPORT, 1), (T.REVIEW_REPORT, 2)} <= found
    assert result.hits[0].node.type is T.RESEARCH and result.missing == []


def test_from_the_story_downstream_reaches_the_merge_request(completed, service):
    story = lineage(completed, T.USER_STORY)[0]

    result = service.trace_downstream(story.artefact_id)

    assert (T.MERGE_REQUEST, 1) in keyed(result)
    assert (T.RESEARCH, 1) not in keyed(result)  # nothing upstream leaks into a downstream trace


def test_downstream_from_the_first_ci_result_reaches_the_corrections_but_not_earlier_work(
    completed, service
):
    chain = service.get_full_chain(completed.workflow_id)
    ci1 = chain.iterations[0].ci_results[0]

    result = service.trace_downstream(ci1.artefact_id, ci1.version)

    found = keyed(result)
    assert (T.ENGINEERING_RUN, 1) in found  # runs are one lineage each: iteration 2 and 3
    runs = [n for n in result.nodes if n.type is T.ENGINEERING_RUN]
    assert sorted(r.iteration for r in runs) == [2, 3]  # not iteration 1, which came first
    assert (T.MERGE_REQUEST, 1) in found


def test_downstream_of_a_specific_version_follows_only_what_was_built_on_it(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    review_v1 = chain.iterations[1].reviews[0]  # the iteration-2 review

    result = service.trace_downstream(review_v1.artefact_id, review_v1.version)

    runs = [n for n in result.nodes if n.type is T.ENGINEERING_RUN]
    assert [r.iteration for r in runs] == [3]  # the correction it asked for, not iteration 2


# ----- versions and unknown ids -----------------------------------------------------------------


def test_the_latest_version_is_traced_by_default_and_a_named_one_on_request(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    reviews = [it.reviews[0] for it in chain.iterations[1:]]
    lineage_id = reviews[0].artefact_id
    assert all(r.artefact_id == lineage_id for r in reviews)

    latest = service.trace_upstream(lineage_id)
    first = service.trace_upstream(lineage_id, 1)

    assert latest.start.version == 2 and first.start.version == 1
    assert (T.CI_RESULT, 3) in keyed(latest) and (T.CI_RESULT, 3) not in keyed(first)


def test_a_row_id_names_that_exact_version(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    review_v1 = chain.iterations[1].reviews[0]

    result = service.trace_upstream(review_v1.row_id)

    assert result.start.key == review_v1.key


def test_an_unknown_artefact_or_version_or_workflow_is_a_clear_error(completed, service):
    import uuid

    review = lineage(completed, T.REVIEW_REPORT)[0]
    with pytest.raises(TraceNotFoundError):
        service.trace_upstream(uuid.uuid4())
    with pytest.raises(TraceNotFoundError):
        service.trace_downstream(review.artefact_id, 99)
    with pytest.raises(TraceNotFoundError):
        service.get_full_chain(uuid.uuid4())


# ----- lookup by what GitLab shows ---------------------------------------------------------------


def test_lookup_by_commit_finds_the_run_and_the_merge_request(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    sha = chain.commit_sha
    assert sha

    matches = service.find_by_commit(sha)

    assert {m.node.type for m in matches} == {T.ENGINEERING_RUN, T.MERGE_REQUEST}
    assert {m.workflow_id for m in matches} == {completed.workflow_id}
    assert [m.node.iteration for m in matches if m.node.type is T.ENGINEERING_RUN] == [3]


def test_lookup_by_an_earlier_iterations_commit_finds_that_iterations_run(completed, service):
    chain = service.get_full_chain(completed.workflow_id)
    first_sha = chain.iterations[0].commit_sha
    assert first_sha

    (match,) = service.find_by_commit(first_sha)

    assert match.node.type is T.ENGINEERING_RUN and match.node.iteration == 1


def test_lookup_by_a_commit_prefix_and_not_by_a_wrong_or_malformed_one(completed, service):
    sha = service.get_full_chain(completed.workflow_id).commit_sha
    assert sha

    assert service.find_by_commit(sha[:8].upper())
    assert service.find_by_commit("0" * 40) == []
    for bad in ("", "abc", "zzzzzzzz", "a'; DROP TABLE artefacts;--", sha + "0" * 30):
        with pytest.raises(ValueError):
            service.find_by_commit(bad)


def test_lookup_by_mr_iid_and_by_url_finds_the_workflow(completed, service):
    by_iid = service.find_by_mr(iid=7)
    url = completed.mr_result.url
    assert url
    by_url = service.find_by_mr(url=url)
    by_slash = service.find_by_mr(url=url + "/")

    for matches in (by_iid, by_url, by_slash):
        assert [m.workflow_id for m in matches] == [completed.workflow_id]
        assert matches[0].node.type is T.MERGE_REQUEST
    assert service.find_by_mr(iid=99999) == []
    with pytest.raises(ValueError):
        service.find_by_mr()
    with pytest.raises(ValueError):
        service.find_by_mr(iid=7, url=url)


def test_starting_from_an_mr_iid_leads_back_to_the_research(completed, service):
    (match,) = service.find_by_mr(iid=7)

    upstream = service.trace_upstream(match.node.artefact_id)

    assert [r.type for r in upstream.roots] == [T.RESEARCH]


# ----- the MR description reads from the same source ---------------------------------------------


def test_the_mr_descriptions_traceability_ids_are_exactly_the_services(completed, service):
    description = completed.gitlab.create_calls[0]["description"]
    section = description.split("## Traceability", 1)[1]
    chain = service.get_full_chain(completed.workflow_id)
    refs = trace_references(chain)

    # The description shows each artefact by a short id (the first 8 characters of its UUID) and
    # each iteration by its commit's short SHA and the CI result's and review's own labels.
    def shown(full: str | None) -> bool:
        return bool(full) and str(full)[:8] in section

    def label(ref: str | None) -> str:  # "<uuid> v1 (val-1234abcd)" -> "val-1234abcd"
        return str(ref).rsplit("(", 1)[-1].rstrip(")")

    for expected in (*refs.research, refs.opportunity, refs.story, refs.design):
        assert shown(expected), expected
    assert len(refs.iterations) == 3
    for it in refs.iterations:
        assert shown(it.commit_sha) and label(it.ci_result) in section
    assert label(refs.iterations[-1].engineering_run) in section  # the run the MR came from
    reviewed = [it for it in refs.iterations if it.review]
    assert len(reviewed) == 2 and all(label(it.review) in section for it in reviewed)
    assert "Correction iterations (3)" in section


def test_every_artefact_id_in_the_description_is_in_the_chain(completed, service):
    import re

    description = completed.gitlab.create_calls[0]["description"]
    chain = service.get_full_chain(completed.workflow_id)
    known = {str(n.artefact_id) for n in chain.ordered}

    uuids = set(
        re.findall(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", description)
    )

    uuids.discard(str(completed.workflow_id))
    assert uuids and uuids <= known


def test_the_final_iid_is_recorded_against_the_chain_in_the_audit_log(completed, service):
    events = [
        e
        for e in AuditService(completed.db).list_for_workflow(completed.workflow_id)
        if (e.event_metadata or {}).get("event") == "mr_traceability_finalised"
    ]

    (event,) = events
    assert event.event_type is AuditEventType.MR_CREATION
    meta = event.event_metadata
    assert meta["mr_iid"] == 7 and meta["iterations"] == 3
    assert meta["description_ids_match_trace"] is True
    assert meta["mr_ref"].endswith("(!7)")
    chain_mr = service.get_full_chain(completed.workflow_id).merge_request
    assert chain_mr is not None and meta["mr_artefact_id"] == str(chain_mr.artefact_id)
