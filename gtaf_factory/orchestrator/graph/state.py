"""Graph state — IDs and small routing data only, never artefact content.

Per the approved Phase 1 design, ``WorkflowGraphState`` is the only piece
of data LangGraph threads between nodes and persists in its checkpointer.
It deliberately holds nothing an application service already owns:

- No artefact payloads (opportunity/user-story/design JSON) — those live
  in ``Artefact.content`` (Postgres), fetched fresh by each node through
  the relevant service.
- No audit/approval records — those are ``AuditEvent``/``Approval`` rows,
  written by the services, never by graph code.
- No copy of ``Workflow.current_state`` as the source of truth — the
  database row is authoritative; graph state only carries the IDs needed
  to look it and its artefacts back up.

``thread_id`` for every graph run is the workflow's own ``workflow_id``
(as a string) — see ``gtaf_factory.orchestrator.graph.build.run_config``.
"""

from dataclasses import dataclass
from typing import Literal, TypedDict

#: The only decision values a resume may carry. Anything else is rejected
#: explicitly (see ``gtaf_factory.orchestrator.graph.nodes.route_after_approval``) —
#: never silently defaulted to "approve".
ApprovalDecisionValue = Literal["approve", "reject", "revise", "cancel"]

VALID_APPROVAL_DECISIONS: frozenset[str] = frozenset({"approve", "reject", "revise", "cancel"})


class WorkflowGraphState(TypedDict, total=False):
    """LangGraph state for one workflow run. IDs/routing data only.

    Fields are stored as ``str`` (not ``uuid.UUID``) because LangGraph
    persists state through its checkpointer's serializer — plain JSON-safe
    primitives avoid any dependency on how that serializer round-trips
    richer types.
    """

    #: The workflow this graph run drives. Always equal to the thread id.
    workflow_id: str

    #: The most recently produced PM artefact IDs, set by ``run_pm`` and
    #: read by nothing downstream today (Design re-fetches the current
    #: User Story from the database) — carried for observability/future
    #: use (e.g. the correction loop), never as the source of truth.
    opportunity_artefact_id: str | None

    user_story_artefact_id: str | None

    #: The Design artefact produced by ``run_design``, if the graph
    #: reached that node successfully.
    design_artefact_id: str | None

    #: How many attempts ``PMAgentService.run``/``DesignAgentService.run``
    #: needed to produce valid output on their most recent call. A small
    #: transient int, not artefact content or a duplicate of anything a
    #: service persists — carried purely so an API route driving the graph
    #: can report the same "attempts" figure the pre-graph endpoints
    #: already return, without a second database round-trip to reconstruct
    #: something no table stores.
    pm_attempts: int
    design_attempts: int

    #: Not read by any node: the correction loop counts runs on ``Workflow.iteration_count``.
    #: Kept so the state's shape stays stable.
    iteration_count: int

    #: The CI step's result: the gate outcome ("passed" | "blocked_correctable" |
    #: "blocked_non_correctable"), the CI result's lineage id and the iteration it judged. Routing
    #: data only; the stored CI result and the workflow row stay the source of truth.
    ci_gate_outcome: str
    ci_result_artefact_id: str | None
    ci_iteration: int | None

    #: The engineering step's result: "completed" | "failed" | "escalated" |
    #: "exhausted" and the iteration it ran (or refused to start). Routing data only.
    engineering_outcome: str
    engineering_iteration: int | None

    #: The review step's result: the outcome ("passed" | "changes_required" |
    #: "escalated" | "failed" | "stalled"), the Reviewer's decision and the review's lineage
    #: id. Routing data only; the stored review and the workflow row stay the source of truth.
    review_outcome: str
    review_decision: str | None
    review_artefact_id: str | None

    #: The Draft merge request step's result: "created" | "adopted" |
    #: "already_recorded" | "failed", the MR artefact's lineage id and IID, and on a failure
    #: its category and whether it is retryable. Routing/observability only; the stored
    #: MERGE_REQUEST artefact and the workflow row stay the source of truth.
    merge_request_outcome: str
    merge_request_artefact_id: str | None
    merge_request_iid: int | None
    merge_request_error_category: str | None
    merge_request_retryable: bool

    #: The last decision a human made at the approval interrupt
    #: ("approve" | "reject" | "revise" | "cancel"), recorded purely for
    #: observability/debugging of a resumed run — routing itself reads the
    #: value passed to ``Command(resume=...)`` directly, not this field.
    last_resume_decision: str | None


@dataclass(frozen=True, slots=True)
class GraphRunResult:
    """What a graph run/resume hands back to its caller (an API route).

    A plain summary of the final/paused ``WorkflowGraphState`` plus
    whether the run is currently paused at the approval interrupt — routes
    use ``is_interrupted`` to decide whether to report "paused for
    approval" rather than inspecting LangGraph's ``StateSnapshot`` shape
    directly.
    """

    workflow_id: str
    is_interrupted: bool
    state: WorkflowGraphState
