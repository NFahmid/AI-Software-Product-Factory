"""Per-run dependencies for graph nodes.

Nodes never construct a ``Session``, a ``PMAgentService``, or a
``DesignAgentService`` themselves — that would duplicate the DI already
done at the API layer (``api/routes/workflows.py``'s
``get_workflow_service``/``get_pm_agent_service``) and would make nodes
harder to test in isolation. Instead, the graph is built per call
(``gtaf_factory.orchestrator.graph.build.build_graph``) closing over a ``GraphDeps``
bundle supplied by the caller — no global singleton, no module-level
graph instance.
"""

from dataclasses import dataclass

from gtaf_factory.orchestrator.ci.step import CiStepService
from gtaf_factory.orchestrator.design.readiness import DesignReadinessService
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.engineer.step import EngineeringStepService
from gtaf_factory.orchestrator.merge_request.service import DraftMergeRequestService
from gtaf_factory.orchestrator.pm.service import PMAgentService
from gtaf_factory.orchestrator.repo_profile.service import RepoProfileService
from gtaf_factory.orchestrator.review.step import ReviewStepService
from gtaf_factory.orchestrator.workflows.service import WorkflowService


@dataclass(frozen=True, slots=True)
class GraphDeps:
    """Everything the graph's nodes need for one run, all bound to the same
    request/test-scoped ``Session`` (mirrors every existing service's own
    single-session-per-unit-of-work convention).
    """

    workflow_service: WorkflowService
    pm_service: PMAgentService
    design_service: DesignAgentService
    design_readiness_service: DesignReadinessService
    #: Only needed by a graph that contains the CI node (``make_run_ci_node``). The shipped
    #: graph ends at READY_FOR_IMPLEMENTATION and does not use it.
    ci_step_service: CiStepService | None = None
    #: Only needed by the delivery graph (``build_graph(..., with_delivery=True)``): the
    #: engineering step (iteration choice, escalation at the iteration limit,
    #: ``run_engineering``) and the review step.
    engineering_step_service: EngineeringStepService | None = None
    review_step_service: ReviewStepService | None = None
    #: Optional: when given, a passed review continues to the Draft merge
    #: request node; without it the delivery loop still ends at REVIEW_PASSED.
    merge_request_service: DraftMergeRequestService | None = None
    #: Optional: when given, ``run_pm`` first describes the target repository (once per commit,
    #: cached) so the PM Agent knows what already exists. Without it, or when profiling fails,
    #: the PM Agent runs exactly as it always did.
    repo_profile_service: RepoProfileService | None = None
