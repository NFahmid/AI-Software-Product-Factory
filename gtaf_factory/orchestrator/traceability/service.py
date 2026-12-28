"""Trace an artefact upstream to its research, or downstream to its merge request.

``TraceabilityService`` is the only part that touches the database. It loads one workflow's
artefacts with a single query (the content of a log artefact is left out, so no raw log is ever
read, let alone returned), builds a ``TraceGraph`` and hands it to the pure walks in
``gtaf_factory.orchestrator.traceability.graph``. A walk therefore costs one query, however long the chain.

* ``trace_upstream`` / ``trace_downstream``: from any artefact (latest version, or a named one).
* ``get_full_chain``: the workflow's whole chain in order, with one entry per correction-loop
  iteration, plus the linkage problems found (``validate_workflow``).
* ``find_by_commit`` / ``find_by_mr``: from an identifier GitLab shows (a commit SHA, an MR IID or
  URL) to the artefacts that carry it and so to the workflow.

Reading only: nothing here writes, and nothing here talks to GitLab.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import case, null, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.orchestrator.traceability.graph import (
    FullChain,
    TraceGraph,
    TraceResult,
    build_chain,
    trace_downstream,
    trace_upstream,
)
from gtaf_factory.orchestrator.traceability.models import TraceNode, make_node
from gtaf_factory.orchestrator.traceability.validator import LinkageProblem, find_linkage_problems

_HEX = re.compile(r"^[0-9a-f]{7,64}$")
MAX_LOOKUP_ROWS = 100


class TraceNotFoundError(Exception):
    """The workflow, artefact or version asked for is not stored."""


@dataclass(frozen=True)
class ChainReport:
    chain: FullChain
    problems: list[LinkageProblem]

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass(frozen=True)
class ExternalMatch:
    """An artefact that carries the commit SHA or MR identifier that was looked up."""

    workflow_id: uuid.UUID
    node: TraceNode


_COLUMNS = (
    Artefact.id,
    Artefact.artefact_id,
    Artefact.workflow_id,
    Artefact.type,
    Artefact.version,
    Artefact.status,
    Artefact.produced_by,
    Artefact.model_provider,
    Artefact.prompt_version,
    Artefact.created_at,
    Artefact.parent_ids,
)


def _content_column():  # type: ignore[no-untyped-def]
    """The content, except for log artefacts (bulky, and nothing in them is needed to trace)."""
    return case(
        (Artefact.type == ArtefactType.CODE_EXECUTION_RESULT, null()), else_=Artefact.content
    ).label("content")


def _node(row) -> TraceNode:  # type: ignore[no-untyped-def]
    return make_node(
        row_id=row.id,
        artefact_id=row.artefact_id,
        workflow_id=row.workflow_id,
        type=row.type,
        version=row.version,
        status=row.status,
        produced_by=row.produced_by,
        model_provider=row.model_provider,
        prompt_version=row.prompt_version,
        created_at=row.created_at,
        parent_ids=row.parent_ids,
        content=row.content,
    )


class TraceabilityService:
    def __init__(self, db: Session) -> None:
        self._db = db

    # -- loading ----------------------------------------------------------------------------

    def load_graph(self, workflow_id: uuid.UUID) -> TraceGraph:
        """One query for the whole workflow. Raises ``TraceNotFoundError`` for an unknown one."""
        if self._db.get(Workflow, workflow_id) is None:
            raise TraceNotFoundError(f"workflow {workflow_id} not found")
        rows = self._db.execute(
            select(*_COLUMNS, _content_column()).where(Artefact.workflow_id == workflow_id)
        ).all()
        return TraceGraph(_node(r) for r in rows)

    def locate(self, reference: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID, int | None]:
        """``(workflow id, lineage id, version)`` for a lineage id or a stored row id.

        A lineage id means "the artefact" (version ``None``); a row id names one version.
        """
        row = self._db.execute(
            select(Artefact.workflow_id, Artefact.artefact_id)
            .where(Artefact.artefact_id == reference)
            .limit(1)
        ).first()
        if row is not None:
            return row.workflow_id, row.artefact_id, None
        by_row = self._db.execute(
            select(Artefact.workflow_id, Artefact.artefact_id, Artefact.version).where(
                Artefact.id == reference
            )
        ).first()
        if by_row is None:
            raise TraceNotFoundError(f"artefact {reference} not found")
        return by_row.workflow_id, by_row.artefact_id, by_row.version

    # -- tracing ----------------------------------------------------------------------------

    def trace_upstream(
        self, artefact_id: uuid.UUID, version: int | None = None, *, max_depth: int | None = None
    ) -> TraceResult:
        """Everything ``artefact_id`` was built from, back to the research."""
        return self._walk(trace_upstream, artefact_id, version, max_depth)

    def trace_downstream(
        self, artefact_id: uuid.UUID, version: int | None = None, *, max_depth: int | None = None
    ) -> TraceResult:
        """Everything built on ``artefact_id``, forward to the merge request."""
        return self._walk(trace_downstream, artefact_id, version, max_depth)

    def _walk(self, walk, artefact_id, version, max_depth) -> TraceResult:  # type: ignore[no-untyped-def]
        workflow_id, lineage, located_version = self.locate(artefact_id)
        wanted = version if version is not None else located_version
        graph = self.load_graph(workflow_id)
        result = walk(graph, lineage, wanted, max_depth=max_depth)
        if result is None:
            raise TraceNotFoundError(f"artefact {artefact_id} version {wanted} not found")
        assert isinstance(result, TraceResult)
        return result

    def get_full_chain(self, workflow_id: uuid.UUID) -> FullChain:
        return build_chain(self.load_graph(workflow_id), workflow_id)

    def get_chain_report(self, workflow_id: uuid.UUID) -> ChainReport:
        """The chain and the linkage problems, from one load of the workflow."""
        graph = self.load_graph(workflow_id)
        return ChainReport(build_chain(graph, workflow_id), find_linkage_problems(graph))

    def validate_workflow(self, workflow_id: uuid.UUID) -> list[LinkageProblem]:
        """Every missing, dangling, cyclic or unreachable parent link (empty = no orphans)."""
        return find_linkage_problems(self.load_graph(workflow_id))

    # -- external identifiers ---------------------------------------------------------------

    def find_by_commit(self, sha: str) -> list[ExternalMatch]:
        """Artefacts recording this commit (a full SHA, or a prefix of at least 7 hex digits):
        the engineering run(s) that made it and the merge request that carries it."""
        candidate = sha.strip().lower()
        if not _HEX.fullmatch(candidate):
            raise ValueError("a commit must be 7 to 64 hexadecimal characters")
        stmt = select(*_COLUMNS, _content_column()).where(
            Artefact.type.in_([ArtefactType.ENGINEERING_RUN, ArtefactType.MERGE_REQUEST]),
            Artefact.content["commit_sha"].astext.like(candidate + "%"),
        )
        return self._matches(stmt)

    def find_by_mr(self, iid: int | None = None, url: str | None = None) -> list[ExternalMatch]:
        """The merge request artefact(s) for an MR IID or URL. An IID is only unique within a
        GitLab project, so more than one match is possible; each names its repository."""
        if (iid is None) == (url is None):
            raise ValueError("give exactly one of iid or url")
        stmt = select(*_COLUMNS, _content_column()).where(
            Artefact.type == ArtefactType.MERGE_REQUEST
        )
        if iid is not None:
            stmt = stmt.where(Artefact.content["mr_iid"].astext == str(int(iid)))
        else:
            assert url is not None
            stmt = stmt.where(Artefact.content["mr_url"].astext == url.strip().rstrip("/"))
        return self._matches(stmt)

    def _matches(self, stmt) -> list[ExternalMatch]:  # type: ignore[no-untyped-def]
        rows = self._db.execute(
            stmt.order_by(Artefact.created_at.desc()).limit(MAX_LOOKUP_ROWS)
        ).all()
        newest: dict[uuid.UUID, TraceNode] = {}
        for row in rows:
            node = _node(row)
            if node.artefact_id not in newest or node.version > newest[node.artefact_id].version:
                newest[node.artefact_id] = node
        return [
            ExternalMatch(n.workflow_id, n)
            for n in sorted(newest.values(), key=lambda n: n.created_at, reverse=True)
        ]
