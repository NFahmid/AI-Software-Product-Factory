"""Flag any artefact whose parent links are missing or wrong.

Pure: it reads a ``TraceGraph`` and returns a list of problems (empty = every artefact is linked
into the chain). Checked for *every stored version*, because each version row carries its own
``parent_ids``:

* ``DANGLING_PARENT``: a parent lineage id that does not exist (or is in another workflow, which
  the graph, built from one workflow, cannot see);
* ``MALFORMED_PARENT``: a parent id that is not a UUID;
* ``DANGLING_PIN``: a pin names a version of a parent that is not stored;
* ``SELF_PARENT`` and ``CYCLE``;
* ``NO_PARENTS``: a non-root artefact with no parent at all (an orphan);
* ``MISSING_REQUIRED_PARENT``: the parents it has do not include what its type is built from
  (a design needs a story, a merge request a review and an engineering run, ...);
* ``NO_RESEARCH_ROOT``: following its parents never reaches a research artefact, so "what
  research is this from?" has no answer;
* ``BROKEN_ITERATION_CHAIN``: an engineering run of iteration N > 1 from which the run of
  iteration N - 1 cannot be reached, so the correction loop's history is not one chain.

``REQUIRED_PARENTS`` is the chain's rule table: each entry is a list of alternatives, and at
least one of every alternative group must be among the artefact's parents.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass
from typing import Any

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.traceability.graph import TraceGraph, find_cycles, trace_upstream
from gtaf_factory.orchestrator.traceability.models import NodeKey, Resolution, TraceNode

T = ArtefactType


class LinkageProblemCode(enum.StrEnum):
    DANGLING_PARENT = "DANGLING_PARENT"
    MALFORMED_PARENT = "MALFORMED_PARENT"
    DANGLING_PIN = "DANGLING_PIN"
    SELF_PARENT = "SELF_PARENT"
    CYCLE = "CYCLE"
    NO_PARENTS = "NO_PARENTS"
    MISSING_REQUIRED_PARENT = "MISSING_REQUIRED_PARENT"
    NO_RESEARCH_ROOT = "NO_RESEARCH_ROOT"
    BROKEN_ITERATION_CHAIN = "BROKEN_ITERATION_CHAIN"


#: The roots of the chain: they are made from a human's problem statement, not from an artefact.
ROOT_TYPES: frozenset[ArtefactType] = frozenset({T.RESEARCH})

#: type -> groups of acceptable parent types; every group must be satisfied by some parent.
REQUIRED_PARENTS: dict[ArtefactType, tuple[frozenset[ArtefactType], ...]] = {
    T.PRODUCT_OPPORTUNITY: (frozenset({T.RESEARCH}),),
    T.EPIC: (frozenset({T.PRODUCT_OPPORTUNITY}),),
    # Epics are not produced yet, so a story comes straight from its opportunity.
    T.USER_STORY: (frozenset({T.PRODUCT_OPPORTUNITY, T.EPIC}),),
    T.DESIGN: (frozenset({T.USER_STORY}),),
    T.ENGINEERING_TASK: (frozenset({T.USER_STORY}), frozenset({T.DESIGN})),
    T.ENGINEERING_RUN: (frozenset({T.USER_STORY}), frozenset({T.DESIGN})),
    T.CODE_EXECUTION_RESULT: (frozenset({T.ENGINEERING_RUN}),),
    T.CI_RESULT: (frozenset({T.ENGINEERING_RUN}),),
    T.REVIEW_REPORT: (frozenset({T.ENGINEERING_RUN}), frozenset({T.CI_RESULT})),
    T.MERGE_REQUEST: (frozenset({T.REVIEW_REPORT}), frozenset({T.ENGINEERING_RUN})),
    T.ESCALATION_REPORT: (frozenset({T.ENGINEERING_RUN}),),
}


@dataclass(frozen=True)
class LinkageProblem:
    code: LinkageProblemCode
    artefact_id: uuid.UUID
    version: int
    type: ArtefactType
    message: str
    parent_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "artefact_id": str(self.artefact_id),
            "version": self.version,
            "type": self.type.value,
            "parent_id": self.parent_id,
            "message": self.message,
        }


def find_linkage_problems(graph: TraceGraph) -> list[LinkageProblem]:
    problems: list[LinkageProblem] = []

    def add(
        node: TraceNode, code: LinkageProblemCode, message: str, parent_id: str | None = None
    ) -> None:
        problems.append(
            LinkageProblem(code, node.artefact_id, node.version, node.type, message, parent_id)
        )

    nodes = graph.nodes
    for node in nodes:
        edges = graph.parents_of(node)
        for edge in edges:
            if edge.resolution is Resolution.MISSING:
                add(
                    node,
                    LinkageProblemCode.DANGLING_PARENT,
                    f"parent {edge.parent_artefact_id} does not exist in this workflow",
                    edge.parent_artefact_id,
                )
            elif edge.resolution is Resolution.MALFORMED:
                add(
                    node,
                    LinkageProblemCode.MALFORMED_PARENT,
                    f"parent id {edge.parent_artefact_id!r} is not a UUID",
                    edge.parent_artefact_id,
                )
            elif edge.pin_version_missing:
                add(
                    node,
                    LinkageProblemCode.DANGLING_PIN,
                    f"the version of parent {edge.parent_artefact_id} that this artefact names "
                    "is not stored",
                    edge.parent_artefact_id,
                )
            if str(node.artefact_id) == edge.parent_artefact_id:
                add(node, LinkageProblemCode.SELF_PARENT, "an artefact lists itself as a parent")

        if node.type in ROOT_TYPES:
            continue
        if not node.parent_ids:
            add(node, LinkageProblemCode.NO_PARENTS, f"{node.type.value} has no parent: an orphan")
            continue
        parent_types = {
            graph.node(e.parent).type
            for e in edges
            if e.parent is not None and e.parent != node.key
        }
        for group in REQUIRED_PARENTS.get(node.type, ()):
            if not group & parent_types:
                wanted = " or ".join(sorted(g.value for g in group))
                add(
                    node,
                    LinkageProblemCode.MISSING_REQUIRED_PARENT,
                    f"{node.type.value} must be linked to a {wanted}",
                )

    for cycle in find_cycles(graph):
        first = graph.node(cycle[0])
        names = " -> ".join(f"{graph.node(k).type.value} v{k[1]}" for k in cycle)
        add(first, LinkageProblemCode.CYCLE, f"parent links form a cycle: {names}")

    problems.extend(_iteration_chain_problems(graph))
    for node in nodes:
        if node.type not in ROOT_TYPES and not _path_exists(graph, node.key):
            add(
                node,
                LinkageProblemCode.NO_RESEARCH_ROOT,
                "following the parents never reaches a research artefact",
            )
    return problems


def _iteration_chain_problems(graph: TraceGraph) -> list[LinkageProblem]:
    """Every engineering run after the first must lead back to the run before it."""
    latest: dict[uuid.UUID, TraceNode] = {}
    for run in graph.of_type(T.ENGINEERING_RUN):
        if run.iteration is not None and (
            run.artefact_id not in latest or run.version > latest[run.artefact_id].version
        ):
            latest[run.artefact_id] = run
    by_iteration: dict[int, set[uuid.UUID]] = {}
    for run in latest.values():
        assert run.iteration is not None
        by_iteration.setdefault(run.iteration, set()).add(run.artefact_id)
    found: list[LinkageProblem] = []
    for run in latest.values():
        assert run.iteration is not None
        earlier = by_iteration.get(run.iteration - 1)
        if run.iteration < 2 or not earlier:
            continue
        result = trace_upstream(graph, run.artefact_id, run.version)
        reached = {n.artefact_id for n in result.nodes} if result else set()
        if not earlier & reached:
            found.append(
                LinkageProblem(
                    LinkageProblemCode.BROKEN_ITERATION_CHAIN,
                    run.artefact_id,
                    run.version,
                    run.type,
                    f"the engineering run of iteration {run.iteration} is not linked to the run "
                    f"of iteration {run.iteration - 1}",
                )
            )
    return found


def _path_exists(graph: TraceGraph, key: NodeKey) -> bool:
    """Does some path of parents lead from ``key`` to a research artefact? (Visited set: a cycle
    cannot loop forever.)"""
    seen: set[NodeKey] = set()
    stack = [key]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        node = graph.node(current)
        if node.type in ROOT_TYPES:
            return True
        stack.extend(e.parent for e in graph.parents_of(node) if e.parent is not None)
    return False
