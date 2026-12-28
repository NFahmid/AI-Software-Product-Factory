"""An in-memory graph of one workflow's artefacts, and the walks over it.

``parent_ids`` names parent *lineages*, but a lineage has versions, so every edge is resolved to
one version (``TraceGraph.parents_of``):

1. **pinned**: the child's content says which version it was built on (``TraceNode.pins``);
2. **timeline**: otherwise the newest version that existed when the child was written;
3. **latest**: if nothing older than the child exists, the newest version.

A parent lineage that does not exist is a *missing* edge, never an exception: tracing reports it
and carries on. The walks are iterative with a visited set, so a cycle (which the artefact service
makes hard to create but a bad migration or a hand-written row could) ends the walk and is
reported, never loops. The graph is built once from one load of the workflow, so a walk issues no
queries (no N+1).

Everything here is pure: the same nodes always give the same answer.
"""

from __future__ import annotations

import uuid
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.traceability.models import Edge, NodeKey, Resolution, TraceNode


@dataclass(frozen=True)
class TraceHit:
    node: TraceNode
    depth: int  # edges from the start (0 = the start itself)


@dataclass(frozen=True)
class TraceResult:
    direction: str  # "upstream" | "downstream"
    start: TraceNode
    hits: list[TraceHit]
    edges: list[Edge]  # the edges walked, in the order they were met
    missing: list[Edge]  # parents that do not exist (upstream only)
    cycles: list[list[NodeKey]]  # cycles found among the visited nodes
    truncated: bool = False  # max_depth stopped the walk

    @property
    def nodes(self) -> list[TraceNode]:
        return [h.node for h in self.hits]

    @property
    def roots(self) -> list[TraceNode]:
        """Upstream: the research the start came from."""
        return [h.node for h in self.hits if h.node.type is ArtefactType.RESEARCH]


class TraceGraph:
    def __init__(self, nodes: Iterable[TraceNode]) -> None:
        self._by_lineage: dict[uuid.UUID, list[TraceNode]] = defaultdict(list)
        for node in nodes:
            self._by_lineage[node.artefact_id].append(node)
        for versions in self._by_lineage.values():
            versions.sort(key=lambda n: n.version)
        self._edges: dict[NodeKey, list[Edge]] = {}
        self._children: dict[NodeKey, list[TraceNode]] | None = None
        self._children_of_lineage: dict[uuid.UUID, list[TraceNode]] | None = None

    # -- lookup -----------------------------------------------------------------------------

    @property
    def nodes(self) -> list[TraceNode]:
        """Every node, oldest first (ties broken by lineage then version, so it is stable)."""
        flat = [n for versions in self._by_lineage.values() for n in versions]
        return sorted(flat, key=lambda n: (n.created_at, str(n.artefact_id), n.version))

    def lineages(self) -> list[uuid.UUID]:
        return list(self._by_lineage)

    def versions(self, artefact_id: uuid.UUID) -> list[TraceNode]:
        return list(self._by_lineage.get(artefact_id, []))

    def latest(self, artefact_id: uuid.UUID) -> TraceNode | None:
        versions = self._by_lineage.get(artefact_id)
        return versions[-1] if versions else None

    def get(self, artefact_id: uuid.UUID, version: int | None = None) -> TraceNode | None:
        """The latest version of ``artefact_id``, or the named one (None if it is not stored)."""
        if version is None:
            return self.latest(artefact_id)
        for node in self._by_lineage.get(artefact_id, []):
            if node.version == version:
                return node
        return None

    def of_type(self, *types: ArtefactType) -> list[TraceNode]:
        return [n for n in self.nodes if n.type in types]

    # -- edges ------------------------------------------------------------------------------

    def parents_of(self, node: TraceNode) -> list[Edge]:
        """One edge per entry of ``node.parent_ids``, each resolved to a version (or missing)."""
        cached = self._edges.get(node.key)
        if cached is None:
            cached = [self._resolve(node, pid) for pid in node.parent_ids]
            self._edges[node.key] = cached
        return cached

    def _resolve(self, child: TraceNode, parent_id: str) -> Edge:
        try:
            lineage = uuid.UUID(parent_id)
        except (ValueError, AttributeError):
            return Edge(child.key, parent_id, None, Resolution.MALFORMED)
        versions = self._by_lineage.get(lineage)
        if not versions:
            return Edge(child.key, parent_id, None, Resolution.MISSING)
        pin = child.pins.get(parent_id)
        pin_missing = False
        if pin is not None:
            for candidate in versions:
                if candidate.version == pin:
                    return Edge(child.key, parent_id, candidate.key, Resolution.PINNED)
            pin_missing = True
        older = [v for v in versions if v.created_at <= child.created_at]
        if older:
            return Edge(child.key, parent_id, older[-1].key, Resolution.TIMELINE, pin_missing)
        return Edge(child.key, parent_id, versions[-1].key, Resolution.LATEST, pin_missing)

    def _children_index(self) -> dict[NodeKey, list[TraceNode]]:
        if self._children is None:
            by_key: dict[NodeKey, list[TraceNode]] = defaultdict(list)
            by_lineage: dict[uuid.UUID, list[TraceNode]] = defaultdict(list)
            for node in self.nodes:
                for edge in self.parents_of(node):
                    if edge.parent is not None:
                        by_key[edge.parent].append(node)
                        if node not in by_lineage[edge.parent[0]]:
                            by_lineage[edge.parent[0]].append(node)
            self._children = by_key
            self._children_of_lineage = by_lineage
        return self._children

    def children_of(self, node: TraceNode) -> list[TraceNode]:
        """Nodes built on exactly this version of ``node``."""
        return list(self._children_index().get(node.key, []))

    def children_of_lineage(self, artefact_id: uuid.UUID) -> list[TraceNode]:
        """Nodes built on any version of the lineage."""
        self._children_index()
        assert self._children_of_lineage is not None
        return list(self._children_of_lineage.get(artefact_id, []))

    def node(self, key: NodeKey) -> TraceNode:
        found = self.get(key[0], key[1])
        if found is None:  # a key taken from this graph's own edges
            raise KeyError(key)
        return found


# ----- walks ----------------------------------------------------------------------------------


def trace_upstream(
    graph: TraceGraph,
    artefact_id: uuid.UUID,
    version: int | None = None,
    *,
    max_depth: int | None = None,
) -> TraceResult | None:
    """Everything ``artefact_id`` (latest version, or ``version``) was built from, back to the
    research. None if the artefact (or that version) is not in the graph."""
    start = graph.get(artefact_id, version)
    if start is None:
        return None
    visited: dict[NodeKey, int] = {start.key: 0}
    hits = [TraceHit(start, 0)]
    edges: list[Edge] = []
    missing: list[Edge] = []
    truncated = False
    queue: deque[TraceNode] = deque([start])
    while queue:
        node = queue.popleft()
        depth = visited[node.key]
        for edge in graph.parents_of(node):
            if edge.parent is None:
                missing.append(edge)
                continue
            edges.append(edge)
            if edge.parent in visited:
                continue
            if max_depth is not None and depth + 1 > max_depth:
                truncated = True
                continue
            visited[edge.parent] = depth + 1
            parent = graph.node(edge.parent)
            hits.append(TraceHit(parent, depth + 1))
            queue.append(parent)
    return TraceResult(
        "upstream", start, hits, edges, missing, find_cycles(graph, set(visited)), truncated
    )


def trace_downstream(
    graph: TraceGraph,
    artefact_id: uuid.UUID,
    version: int | None = None,
    *,
    max_depth: int | None = None,
) -> TraceResult | None:
    """Everything built on ``artefact_id``, forward to the merge request.

    Without ``version`` the start is the latest version and its children are the nodes built on
    *any* version of the lineage (a story revised twice still leads to the design built on its
    first version). With ``version`` only nodes built on exactly that version are followed. From
    the children on, only nodes built on exactly the version reached are followed, so an earlier
    iteration never leaks into a later one through a shared review or CI lineage.
    """
    start = graph.get(artefact_id, version)
    if start is None:
        return None
    visited: dict[NodeKey, int] = {start.key: 0}
    hits = [TraceHit(start, 0)]
    edges: list[Edge] = []
    truncated = False
    queue: deque[TraceNode] = deque([start])
    while queue:
        node = queue.popleft()
        depth = visited[node.key]
        any_version = node.key == start.key and version is None
        children = (
            graph.children_of_lineage(node.artefact_id) if any_version else graph.children_of(node)
        )
        for child in children:
            for edge in graph.parents_of(child):
                if edge.parent is None:
                    continue
                if (any_version and edge.parent[0] == node.artefact_id) or edge.parent == node.key:
                    edges.append(edge)
            if child.key in visited:
                continue
            if max_depth is not None and depth + 1 > max_depth:
                truncated = True
                continue
            visited[child.key] = depth + 1
            hits.append(TraceHit(child, depth + 1))
            queue.append(child)
    return TraceResult(
        "downstream", start, hits, edges, [], find_cycles(graph, set(visited)), truncated
    )


def find_cycles(graph: TraceGraph, restrict: set[NodeKey] | None = None) -> list[list[NodeKey]]:
    """Cycles in the parent graph (each as the list of nodes around it), by iterative DFS.

    ``restrict`` limits the search to those nodes (the ones a walk visited).
    """
    white, grey, black = 0, 1, 2
    colour: dict[NodeKey, int] = {}
    cycles: list[list[NodeKey]] = []
    seen_cycles: set[frozenset[NodeKey]] = set()
    keys = [n.key for n in graph.nodes if restrict is None or n.key in restrict]
    for root in keys:
        if colour.get(root, white) != white:
            continue
        stack: list[tuple[NodeKey, list[NodeKey]]] = [(root, _parent_keys(graph, root, restrict))]
        path = [root]
        colour[root] = grey
        while stack:
            current, pending = stack[-1]
            if not pending:
                colour[current] = black
                stack.pop()
                path.pop()
                continue
            nxt = pending.pop()
            state = colour.get(nxt, white)
            if state == grey:
                cycle = path[path.index(nxt) :]
                signature = frozenset(cycle)
                if signature not in seen_cycles:
                    seen_cycles.add(signature)
                    cycles.append(list(cycle))
            elif state == white:
                colour[nxt] = grey
                path.append(nxt)
                stack.append((nxt, _parent_keys(graph, nxt, restrict)))
    return cycles


def _parent_keys(graph: TraceGraph, key: NodeKey, restrict: set[NodeKey] | None) -> list[NodeKey]:
    return [
        e.parent
        for e in graph.parents_of(graph.node(key))
        if e.parent is not None and (restrict is None or e.parent in restrict)
    ]


# ----- the ordered chain ------------------------------------------------------------------------


@dataclass
class IterationTrace:
    """One turn of the correction loop: what was built, checked and judged."""

    iteration: int
    engineering_runs: list[TraceNode] = field(default_factory=list)  # newest version of each
    tasks: list[TraceNode] = field(default_factory=list)
    ci_results: list[TraceNode] = field(default_factory=list)
    reviews: list[TraceNode] = field(default_factory=list)
    logs: list[TraceNode] = field(default_factory=list)
    escalations: list[TraceNode] = field(default_factory=list)

    @property
    def commit_sha(self) -> str | None:
        for run in reversed(self.engineering_runs):
            sha = run.facts.get("commit_sha")
            if sha:
                return str(sha)
        return None


@dataclass
class FullChain:
    workflow_id: uuid.UUID
    research: list[TraceNode]
    opportunities: list[TraceNode]
    epics: list[TraceNode]
    stories: list[TraceNode]
    designs: list[TraceNode]
    iterations: list[IterationTrace]
    merge_requests: list[TraceNode]
    #: nodes that belong to none of the stages above (kept so nothing is silently dropped)
    other: list[TraceNode]
    #: every (lineage id, version) in the chain, in chain order
    ordered: list[TraceNode]

    @property
    def story(self) -> TraceNode | None:
        return self.stories[-1] if self.stories else None

    @property
    def design(self) -> TraceNode | None:
        return self.designs[-1] if self.designs else None

    @property
    def merge_request(self) -> TraceNode | None:
        return self.merge_requests[-1] if self.merge_requests else None

    @property
    def commit_sha(self) -> str | None:
        mr = self.merge_request
        if mr is not None and mr.facts.get("commit_sha"):
            return str(mr.facts["commit_sha"])
        for it in reversed(self.iterations):
            if it.commit_sha:
                return it.commit_sha
        return None


def _latest_per_lineage(nodes: list[TraceNode]) -> list[TraceNode]:
    newest: dict[uuid.UUID, TraceNode] = {}
    for n in nodes:
        if n.artefact_id not in newest or n.version > newest[n.artefact_id].version:
            newest[n.artefact_id] = n
    return sorted(newest.values(), key=lambda n: (n.created_at, n.version))


def build_chain(graph: TraceGraph, workflow_id: uuid.UUID) -> FullChain:
    """The workflow's artefacts in chain order, with one ``IterationTrace`` per loop iteration.

    Research, opportunity, story and design come as their latest versions (earlier versions stay
    reachable through ``TraceGraph.versions``); engineering runs, CI results and reviews are
    grouped by the ``iteration`` they record, so a workflow that went round the correction loop
    three times has three entries, in iteration order, none overwritten.
    """
    t = ArtefactType
    nodes = graph.nodes
    stage = {
        "research": _latest_per_lineage([n for n in nodes if n.type is t.RESEARCH]),
        "opportunities": _latest_per_lineage([n for n in nodes if n.type is t.PRODUCT_OPPORTUNITY]),
        "epics": _latest_per_lineage([n for n in nodes if n.type is t.EPIC]),
        "stories": _latest_per_lineage([n for n in nodes if n.type is t.USER_STORY]),
        "designs": _latest_per_lineage([n for n in nodes if n.type is t.DESIGN]),
    }
    iterations: dict[int, IterationTrace] = {}

    def slot(node: TraceNode) -> IterationTrace | None:
        if node.iteration is None:
            return None
        return iterations.setdefault(node.iteration, IterationTrace(node.iteration))

    runs = _latest_per_lineage([n for n in nodes if n.type is t.ENGINEERING_RUN])
    grouped: set[NodeKey] = set()
    for node in runs:
        if (it := slot(node)) is not None:
            it.engineering_runs.append(node)
            grouped.update(v.key for v in graph.versions(node.artefact_id))
    for node in nodes:  # every version of these, oldest first: a re-run keeps its history
        target = {
            t.ENGINEERING_TASK: "tasks",
            t.CI_RESULT: "ci_results",
            t.REVIEW_REPORT: "reviews",
            t.CODE_EXECUTION_RESULT: "logs",
            t.ESCALATION_REPORT: "escalations",
        }.get(node.type)
        if target is None:
            continue
        it = slot(node)
        if it is None:
            continue
        getattr(it, target).append(node)
        grouped.add(node.key)
    # a log artefact records no iteration of its own: attach it to the run it is a child of
    for node in nodes:
        if node.type is t.CODE_EXECUTION_RESULT and node.key not in grouped:
            for edge in graph.parents_of(node):
                parent = graph.node(edge.parent) if edge.parent else None
                if parent is not None and parent.iteration is not None:
                    it = iterations.setdefault(parent.iteration, IterationTrace(parent.iteration))
                    it.logs.append(node)
                    grouped.add(node.key)
                    break
    ordered_iterations = [iterations[i] for i in sorted(iterations)]
    merge_requests = _latest_per_lineage([n for n in nodes if n.type is t.MERGE_REQUEST])

    ordered: list[TraceNode] = []
    for group in (
        stage["research"],
        stage["opportunities"],
        stage["epics"],
        stage["stories"],
        stage["designs"],
    ):
        ordered.extend(group)
    for it in ordered_iterations:
        ordered.extend(
            it.tasks + it.engineering_runs + it.logs + it.ci_results + it.reviews + it.escalations
        )
    ordered.extend(merge_requests)
    # Nothing is silently dropped: an iteration-bound artefact that records no iteration, and
    # the types the chain has no stage for, are listed here.
    iteration_types = {
        t.ENGINEERING_RUN,
        t.ENGINEERING_TASK,
        t.CI_RESULT,
        t.REVIEW_REPORT,
        t.CODE_EXECUTION_RESULT,
        t.ESCALATION_REPORT,
    }
    other = [
        n
        for n in nodes
        if (n.type in iteration_types and n.key not in grouped) or n.type is t.ACCEPTANCE_CRITERIA
    ]
    return FullChain(
        workflow_id=workflow_id,
        research=stage["research"],
        opportunities=stage["opportunities"],
        epics=stage["epics"],
        stories=stage["stories"],
        designs=stage["designs"],
        iterations=ordered_iterations,
        merge_requests=merge_requests,
        other=other,
        ordered=ordered,
    )
