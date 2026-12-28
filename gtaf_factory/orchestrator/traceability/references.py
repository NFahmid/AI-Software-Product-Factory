"""The identifiers a human reads off a chain: one source for the API and the MR description.

``trace_references`` turns a ``FullChain`` into plain strings and per-iteration rows. The Draft
merge request's Traceability section and the trace API both read these, so the ids in the merge
request description are, by construction, the ids the service returns.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from gtaf_factory.orchestrator.traceability.graph import FullChain, IterationTrace
from gtaf_factory.orchestrator.traceability.models import TraceNode


def format_ref(node: TraceNode, *, with_display: bool = False) -> str:
    """``<lineage id> v<version>``, plus ``(<display id>)`` when asked and there is one."""
    ref = f"{node.artefact_id} v{node.version}"
    if with_display and node.display_id:
        return f"{ref} ({node.display_id})"
    return ref


@dataclass(frozen=True)
class IterationRef:
    iteration: int
    engineering_run: str  # "<id> vN (eng-...)"
    commit_sha: str | None
    ci_result: str | None
    review: str | None
    review_decision: str | None


@dataclass(frozen=True)
class TraceReferences:
    research: list[str] = field(default_factory=list)  # lineage ids
    opportunity: str = ""
    story: str = ""
    design: str = ""
    iterations: list[IterationRef] = field(default_factory=list)
    merge_request: str = ""  # "<id> vN (!iid)" once there is one


def _newest(nodes: list[TraceNode]) -> TraceNode | None:
    return max(nodes, key=lambda n: (n.version, n.created_at)) if nodes else None


def iteration_ref(it: IterationTrace) -> IterationRef:
    run = it.engineering_runs[-1] if it.engineering_runs else None
    ci = _newest(it.ci_results)
    review = _newest(it.reviews)
    return IterationRef(
        iteration=it.iteration,
        engineering_run=format_ref(run, with_display=True) if run else "",
        commit_sha=it.commit_sha,
        ci_result=format_ref(ci, with_display=True) if ci else None,
        review=format_ref(review, with_display=True) if review else None,
        review_decision=(
            str(review.facts["decision"]) if review and "decision" in review.facts else None
        ),
    )


def trace_references(chain: FullChain) -> TraceReferences:
    opportunity = chain.opportunities[-1] if chain.opportunities else None
    mr = chain.merge_request
    return TraceReferences(
        research=[str(n.artefact_id) for n in chain.research],
        opportunity=format_ref(opportunity) if opportunity else "",
        story=format_ref(chain.story) if chain.story else "",
        design=format_ref(chain.design) if chain.design else "",
        iterations=[iteration_ref(it) for it in chain.iterations],
        merge_request=format_ref(mr, with_display=True) if mr else "",
    )
