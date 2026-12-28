"""The linkage validator: orphans, dangling parents, wrong parents, cycles, broken iterations.

Hand-built graphs for each rule (no database), then the same checks against rows in the real
database, including rows written behind the artefact service's back (it refuses a dangling parent,
so only a bad migration or a hand-written row could create one).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.engineering.seed import load_dataset, seed_workflow
from gtaf_factory.orchestrator.traceability import (
    LinkageProblemCode,
    TraceabilityService,
    find_linkage_problems,
)
from tests.escalation.support import make_workflow
from tests.traceability.support import NodeFactory

T = ArtefactType
C = LinkageProblemCode


def codes(graph) -> list[LinkageProblemCode]:  # type: ignore[no-untyped-def]
    return [p.code for p in find_linkage_problems(graph)]


# ----- a clean chain ------------------------------------------------------------------------------


def test_a_complete_chain_has_no_problems():
    f = NodeFactory()
    f.basic_chain()

    assert find_linkage_problems(f.graph()) == []


def test_an_empty_workflow_has_no_problems():
    assert find_linkage_problems(NodeFactory().graph()) == []


# ----- each rule ----------------------------------------------------------------------------------


def test_an_artefact_with_no_parent_is_an_orphan():
    f = NodeFactory()
    f.add(T.RESEARCH)
    story = f.add(T.USER_STORY)  # nothing above it

    problems = find_linkage_problems(f.graph())

    assert {(p.code, p.artefact_id) for p in problems} >= {(C.NO_PARENTS, story.artefact_id)}
    assert C.NO_RESEARCH_ROOT in {p.code for p in problems}


def test_the_research_root_needs_no_parent():
    f = NodeFactory()
    f.add(T.RESEARCH)

    assert codes(f.graph()) == []


def test_a_dangling_parent_is_flagged_with_its_id():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    ghost = uuid.uuid4()
    f.add(T.PRODUCT_OPPORTUNITY, parents=[research.artefact_id, ghost])

    problems = find_linkage_problems(f.graph())

    assert [(p.code, p.parent_id) for p in problems] == [(C.DANGLING_PARENT, str(ghost))]


def test_a_malformed_parent_id_is_flagged():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    f.add(T.PRODUCT_OPPORTUNITY, parents=[research.artefact_id, "oops"])

    assert C.MALFORMED_PARENT in codes(f.graph())


def test_a_pin_to_a_version_that_is_not_stored_is_flagged():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    f.add(
        T.PRODUCT_OPPORTUNITY, parents=[research.artefact_id], pins={str(research.artefact_id): 4}
    )

    assert codes(f.graph()) == [C.DANGLING_PIN]


@pytest.mark.parametrize(
    ("kind", "parent_type", "missing"),
    [
        (T.PRODUCT_OPPORTUNITY, T.USER_STORY, "RESEARCH"),
        (T.USER_STORY, T.RESEARCH, "EPIC or PRODUCT_OPPORTUNITY"),
        (T.DESIGN, T.RESEARCH, "USER_STORY"),
        (T.CI_RESULT, T.USER_STORY, "ENGINEERING_RUN"),
        (T.MERGE_REQUEST, T.USER_STORY, "REVIEW_REPORT"),
    ],
)
def test_an_artefact_linked_to_the_wrong_kind_of_parent_is_flagged(kind, parent_type, missing):
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    wrong = (
        research
        if parent_type is T.RESEARCH
        else f.add(parent_type, parents=[research.artefact_id])
    )
    f.add(kind, parents=[wrong.artefact_id])

    problems = [
        p
        for p in find_linkage_problems(f.graph())
        if p.code is C.MISSING_REQUIRED_PARENT and p.type is kind
    ]

    assert problems and missing in problems[0].message


def test_a_merge_request_needs_both_its_review_and_its_engineering_run():
    f = NodeFactory()
    n = f.basic_chain()
    f.nodes.remove(n["mr"])
    f.add(T.MERGE_REQUEST, parents=[n["review"].artefact_id])  # no engineering run

    problems = find_linkage_problems(f.graph())

    assert [p.code for p in problems] == [C.MISSING_REQUIRED_PARENT]
    assert "ENGINEERING_RUN" in problems[0].message


def test_an_artefact_cannot_be_its_own_parent():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    own = uuid.uuid4()
    f.add(T.PRODUCT_OPPORTUNITY, lineage=own, parents=[research.artefact_id, own])

    found = codes(f.graph())

    assert C.SELF_PARENT in found and C.CYCLE in found


def test_a_cycle_is_flagged_and_does_not_hang():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    a_id, b_id = uuid.uuid4(), uuid.uuid4()
    f.add(T.PRODUCT_OPPORTUNITY, lineage=a_id, parents=[research.artefact_id, b_id])
    f.add(T.USER_STORY, lineage=b_id, parents=[a_id])

    assert C.CYCLE in codes(f.graph())


def test_a_chain_that_never_reaches_research_is_flagged():
    f = NodeFactory()
    a_id, b_id = uuid.uuid4(), uuid.uuid4()
    f.add(T.PRODUCT_OPPORTUNITY, lineage=a_id, parents=[b_id])
    f.add(T.USER_STORY, lineage=b_id, parents=[a_id])  # only each other, no research

    assert C.NO_RESEARCH_ROOT in codes(f.graph())


def test_every_version_row_is_checked_not_only_the_latest():
    f = NodeFactory()
    research = f.add(T.RESEARCH)
    lineage = uuid.uuid4()
    f.add(T.PRODUCT_OPPORTUNITY, lineage=lineage, version=1, parents=[uuid.uuid4()])  # dangling
    f.add(T.PRODUCT_OPPORTUNITY, lineage=lineage, version=2, parents=[research.artefact_id])

    problems = find_linkage_problems(f.graph())

    assert [(p.code, p.version) for p in problems if p.code is C.DANGLING_PARENT] == [
        (C.DANGLING_PARENT, 1)
    ]


# ----- the correction loop's chain ---------------------------------------------------------------


def test_a_later_iteration_not_linked_to_the_one_before_is_a_broken_chain():
    f = NodeFactory()
    n = f.basic_chain()
    f.add(
        T.ENGINEERING_RUN,
        parents=[n["story"].artefact_id, n["design"].artefact_id],  # no link to iteration 1
        iteration=2,
    )

    problems = find_linkage_problems(f.graph())

    assert [p.code for p in problems] == [C.BROKEN_ITERATION_CHAIN]
    assert "iteration 2" in problems[0].message


def test_a_later_iteration_linked_through_a_review_or_directly_is_fine():
    f = NodeFactory()
    n = f.basic_chain()
    f.add(  # reached through the review of iteration 1
        T.ENGINEERING_RUN,
        parents=[n["story"].artefact_id, n["design"].artefact_id, n["review"].artefact_id],
        iteration=2,
    )
    f.add(  # linked to the run of iteration 1 directly
        T.ENGINEERING_RUN,
        parents=[n["story"].artefact_id, n["design"].artefact_id, n["run"].artefact_id],
        iteration=2,
    )

    assert find_linkage_problems(f.graph()) == []


def test_the_first_iteration_needs_no_earlier_one():
    f = NodeFactory()
    f.basic_chain()

    assert C.BROKEN_ITERATION_CHAIN not in codes(f.graph())


# ----- the same, in the real database ----------------------------------------------------------


def _insert(db: Session, workflow_id, kind: ArtefactType, parents: list[str] | None) -> Artefact:
    row = Artefact(
        workflow_id=workflow_id,
        type=kind,
        content={"story_id": "US-X"} if kind is T.USER_STORY else {},
        status=ArtefactStatus.DRAFT,
        parent_ids=parents,
        produced_by="tests",
    )
    db.add(row)
    db.flush()
    return row


def test_rows_written_behind_the_artefact_services_back_are_caught(db: Session):
    workflow = make_workflow(
        db, __import__("gtaf_factory.database.models.workflow", fromlist=["x"]).WorkflowState.NEW
    )
    research = _insert(db, workflow.workflow_id, T.RESEARCH, None)
    orphan = _insert(db, workflow.workflow_id, T.USER_STORY, None)
    ghost = str(uuid.uuid4())
    dangling = _insert(
        db, workflow.workflow_id, T.PRODUCT_OPPORTUNITY, [str(research.artefact_id), ghost]
    )

    problems = TraceabilityService(db).validate_workflow(workflow.workflow_id)

    found = {(p.code, p.artefact_id) for p in problems}
    assert (C.NO_PARENTS, orphan.artefact_id) in found
    assert (C.DANGLING_PARENT, dangling.artefact_id) in found
    assert all(p.to_dict()["code"] for p in problems)  # serialisable for the API


def test_a_parent_in_another_workflow_is_dangling_for_this_one(db: Session):
    from gtaf_factory.database.models.workflow import WorkflowState

    mine = make_workflow(db, WorkflowState.NEW)
    theirs = make_workflow(db, WorkflowState.NEW)
    their_research = _insert(db, theirs.workflow_id, T.RESEARCH, None)
    _insert(db, mine.workflow_id, T.RESEARCH, None)
    stray = _insert(db, mine.workflow_id, T.PRODUCT_OPPORTUNITY, [str(their_research.artefact_id)])

    problems = TraceabilityService(db).validate_workflow(mine.workflow_id)

    assert (C.DANGLING_PARENT, stray.artefact_id) in {(p.code, p.artefact_id) for p in problems}
    assert TraceabilityService(db).validate_workflow(theirs.workflow_id) == []


def test_a_seeded_workflow_traces_back_to_research_like_a_real_one(db: Session):
    seeded = seed_workflow(db, load_dataset())

    service = TraceabilityService(db)

    assert service.validate_workflow(seeded.workflow_id) == []
    upstream = service.trace_upstream(seeded.design.artefact_id)
    assert [n.type for n in upstream.roots] == [T.RESEARCH]
