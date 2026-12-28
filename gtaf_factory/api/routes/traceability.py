"""Read-only traceability endpoints.

Why was this code written? What came out of this research? A reviewer who starts from a GitLab
merge request or a commit finds the workflow with ``/trace/lookup``, then reads the whole chain
with ``/workflows/{id}/trace`` or walks from one artefact with ``/artefacts/{id}/trace``.

Nothing here writes. The responses carry identifiers, versions, producers, timestamps and
statuses only (``gtaf_factory.api.schemas.traceability``): no artefact content, log or prompt can be returned.
Like the approval endpoints they need an ``X-Actor-Id`` header (``get_human_actor_id``, the only
authentication the API has); the older read endpoints do not.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from gtaf_factory.api.dependencies import get_human_actor_id
from gtaf_factory.api.schemas.traceability import (
    ArtefactTraceResponse,
    EdgeEndResponse,
    EdgeResponse,
    FullChainResponse,
    IntegrityResponse,
    IterationResponse,
    LinkageProblemResponse,
    LookupMatchResponse,
    LookupResponse,
    TraceHitResponse,
    TraceNodeResponse,
)
from gtaf_factory.database.session import get_db
from gtaf_factory.orchestrator.traceability import (
    ChainReport,
    IterationTrace,
    TraceabilityService,
    TraceNode,
    TraceNotFoundError,
    TraceResult,
)
from gtaf_factory.orchestrator.traceability.models import Edge

router = APIRouter(tags=["traceability"])


def get_traceability_service(db: Session = Depends(get_db)) -> TraceabilityService:
    return TraceabilityService(db)


def _node(node: TraceNode) -> TraceNodeResponse:
    return TraceNodeResponse.model_validate(node.to_dict())


def _nodes(nodes: list[TraceNode]) -> list[TraceNodeResponse]:
    return [_node(n) for n in nodes]


def _edge(edge: Edge) -> EdgeResponse:
    return EdgeResponse.model_validate(edge.to_dict())


def _iteration(it: IterationTrace) -> IterationResponse:
    return IterationResponse(
        iteration=it.iteration,
        commit_sha=it.commit_sha,
        engineering_runs=_nodes(it.engineering_runs),
        tasks=_nodes(it.tasks),
        ci_results=_nodes(it.ci_results),
        reviews=_nodes(it.reviews),
        execution_results=_nodes(it.logs),
        escalations=_nodes(it.escalations),
    )


def _chain_response(report: ChainReport) -> FullChainResponse:
    chain = report.chain
    return FullChainResponse(
        workflow_id=chain.workflow_id,
        commit_sha=chain.commit_sha,
        research=_nodes(chain.research),
        opportunities=_nodes(chain.opportunities),
        epics=_nodes(chain.epics),
        stories=_nodes(chain.stories),
        designs=_nodes(chain.designs),
        iterations=[_iteration(it) for it in chain.iterations],
        merge_request=_node(chain.merge_request) if chain.merge_request else None,
        other=_nodes(chain.other),
        ordered=_nodes(chain.ordered),
        integrity=IntegrityResponse(
            ok=report.ok,
            problems=[LinkageProblemResponse.model_validate(p.to_dict()) for p in report.problems],
        ),
    )


def _trace_response(result: TraceResult) -> ArtefactTraceResponse:
    return ArtefactTraceResponse(
        direction=result.direction,
        start=_node(result.start),
        nodes=[TraceHitResponse(depth=h.depth, node=_node(h.node)) for h in result.hits],
        edges=[_edge(e) for e in result.edges],
        missing=[_edge(e) for e in result.missing],
        cycles=[
            [EdgeEndResponse(artefact_id=a, version=v) for a, v in cycle] for cycle in result.cycles
        ],
        roots=_nodes(result.roots),
        truncated=result.truncated,
    )


def _not_found(exc: TraceNotFoundError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get(
    "/workflows/{workflow_id}/trace",
    response_model=FullChainResponse,
    summary="The workflow's full traceability chain",
    description=(
        "Research, opportunity, story, design, then one entry per engineering iteration "
        "(run, commit, CI result, review, in order) and the Draft merge request, with the "
        "linkage problems found (`integrity`). Identifiers and metadata only."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        404: {"description": "Workflow not found"},
    },
)
def get_workflow_trace(
    workflow_id: uuid.UUID,
    _actor: str = Depends(get_human_actor_id),
    service: TraceabilityService = Depends(get_traceability_service),
) -> FullChainResponse:
    try:
        return _chain_response(service.get_chain_report(workflow_id))
    except TraceNotFoundError as exc:
        raise _not_found(exc) from exc


@router.get(
    "/artefacts/{artefact_id}/trace",
    response_model=ArtefactTraceResponse,
    summary="Trace one artefact upstream to its research or downstream to its merge request",
    description=(
        "`artefact_id` is the artefact's lineage id (a stored row id also works and names that "
        "version). The latest version is traced unless `version` is given."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        404: {"description": "Artefact or version not found"},
    },
)
def get_artefact_trace(
    artefact_id: uuid.UUID,
    direction: Literal["upstream", "downstream"] = Query(default="upstream"),
    version: int | None = Query(default=None, ge=1),
    max_depth: int | None = Query(default=None, ge=0, le=200),
    _actor: str = Depends(get_human_actor_id),
    service: TraceabilityService = Depends(get_traceability_service),
) -> ArtefactTraceResponse:
    try:
        if direction == "upstream":
            result = service.trace_upstream(artefact_id, version, max_depth=max_depth)
        else:
            result = service.trace_downstream(artefact_id, version, max_depth=max_depth)
    except TraceNotFoundError as exc:
        raise _not_found(exc) from exc
    return _trace_response(result)


@router.get(
    "/trace/lookup",
    response_model=LookupResponse,
    summary="Find the workflow behind a commit or a merge request",
    description=(
        "Give exactly one of `commit` (a full SHA or a prefix of at least 7 hex digits), `mr` "
        "(an MR IID) or `mr_url`. An IID is only unique within a GitLab project, so several "
        "matches are possible; each names its workflow."
    ),
    responses={
        401: {"description": "Missing or blank X-Actor-Id header"},
        422: {"description": "Not exactly one identifier, or a malformed one"},
    },
)
def lookup(
    commit: str | None = Query(default=None, max_length=64),
    mr: int | None = Query(default=None, ge=1),
    mr_url: str | None = Query(default=None, max_length=1000),
    _actor: str = Depends(get_human_actor_id),
    service: TraceabilityService = Depends(get_traceability_service),
) -> LookupResponse:
    given = {k: v for k, v in (("commit", commit), ("mr", mr), ("mr_url", mr_url)) if v is not None}
    if len(given) != 1:
        raise HTTPException(status_code=422, detail="give exactly one of: commit, mr, mr_url")
    try:
        if commit is not None:
            matches = service.find_by_commit(commit)
        elif mr is not None:
            matches = service.find_by_mr(iid=mr)
        else:
            matches = service.find_by_mr(url=mr_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return LookupResponse(
        query={k: str(v) for k, v in given.items()},
        matches=[
            LookupMatchResponse(
                workflow_id=m.workflow_id,
                artefact=_node(m.node),
                trace_path=f"/workflows/{m.workflow_id}/trace",
            )
            for m in matches
        ],
    )
