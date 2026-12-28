"""End-to-end traceability.

Answers "why was this code written?" (``TraceabilityService.trace_upstream``: merge request or
commit back to the research) and "what came out of this research?" (``trace_downstream``), over
the artefacts' ``parent_ids``, with every correction-loop iteration kept in order. The walks and
the linkage validator are pure functions over a ``TraceGraph``; only the service reads the
database. See docs/CODEBASE_GUIDE.md.
"""

from gtaf_factory.orchestrator.traceability.graph import (
    FullChain,
    IterationTrace,
    TraceGraph,
    TraceHit,
    TraceResult,
    build_chain,
    find_cycles,
    trace_downstream,
    trace_upstream,
)
from gtaf_factory.orchestrator.traceability.models import Edge, Resolution, TraceNode
from gtaf_factory.orchestrator.traceability.references import (
    IterationRef,
    TraceReferences,
    format_ref,
    trace_references,
)
from gtaf_factory.orchestrator.traceability.service import (
    ChainReport,
    ExternalMatch,
    TraceabilityService,
    TraceNotFoundError,
)
from gtaf_factory.orchestrator.traceability.validator import (
    REQUIRED_PARENTS,
    LinkageProblem,
    LinkageProblemCode,
    find_linkage_problems,
)

__all__ = [
    "REQUIRED_PARENTS",
    "ChainReport",
    "Edge",
    "ExternalMatch",
    "FullChain",
    "IterationRef",
    "IterationTrace",
    "LinkageProblem",
    "LinkageProblemCode",
    "Resolution",
    "TraceGraph",
    "TraceHit",
    "TraceNode",
    "TraceNotFoundError",
    "TraceReferences",
    "TraceResult",
    "TraceabilityService",
    "build_chain",
    "find_cycles",
    "find_linkage_problems",
    "format_ref",
    "trace_downstream",
    "trace_references",
    "trace_upstream",
]
