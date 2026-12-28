"""Running the PM and Design stages of a workflow: the one implementation the API and the CLI share.

These were the bodies of the ``run-pm`` and ``run-design`` routes. They are unchanged in behaviour:
the route now maps this module's domain exceptions to HTTP, the CLI maps them to messages.

Each function owns its commits, exactly as the routes did: a stage that failed after writing its
``FAILED`` transition and audit trail commits them before the exception leaves, so the failure is
never lost with the rolled-back request.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from gtaf_factory.orchestrator.design.exceptions import (
    DesignGenerationFailedError,
    DesignReadinessCheckFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.graph.build import build_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.resume import has_started
from gtaf_factory.orchestrator.pm.exceptions import PMGenerationFailedError
from gtaf_factory.orchestrator.repo_profile.service import RepoOnboardingFailedError


@dataclass(frozen=True, slots=True)
class PMStageResult:
    opportunity_artefact_id: uuid.UUID
    user_story_artefact_id: uuid.UUID
    attempts: int


@dataclass(frozen=True, slots=True)
class DesignStageResult:
    design_artefact_id: uuid.UUID
    attempts: int


def run_pm_stage(
    deps: GraphDeps, checkpointer: BaseCheckpointSaver, workflow_id: uuid.UUID
) -> PMStageResult:
    """Run the PM Agent through the graph's ``run_pm`` node (a first run or a revision run).

    Invoked as a fresh ``graph.invoke`` every time, including for a revision: ``run_pm`` re-derives
    "first run vs. revision" from the database, never from graph state, so a fresh start reaches
    the same ``AWAITING_PRODUCT_APPROVAL`` outcome and lands the graph back at its approval
    interrupt. See the ``run-pm`` route's history for the reasoning.
    """
    graph = build_graph(deps, checkpointer)
    try:
        result = graph.invoke(
            {"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id))
        )
    except (PMGenerationFailedError, RepoOnboardingFailedError):
        # The service already wrote the FAILED transition and audit trail; every service shares
        # this unit of work's Session, so one commit keeps all of it.
        deps.workflow_service.commit()
        raise
    deps.workflow_service.commit()
    return PMStageResult(
        opportunity_artefact_id=uuid.UUID(result["opportunity_artefact_id"]),
        user_story_artefact_id=uuid.UUID(result["user_story_artefact_id"]),
        attempts=result["pm_attempts"],
    )


def run_design_stage(
    deps: GraphDeps,
    checkpointer: BaseCheckpointSaver,
    workflow_id: uuid.UUID,
    *,
    advance: bool = True,
) -> DesignStageResult:
    """Run the Design Agent, then the deterministic readiness gate, for an approved workflow.

    The Design is generated through the graph's ``run_design`` node entered with
    ``Command(goto=...)``. **That direct jump does not traverse the node's static edge to
    ``check_design_ready``** (confirmed against langgraph 1.2.12), so the readiness gate is called
    here explicitly; if a later LangGraph runs it too, the second call is a harmless no-op
    (``advance_to_ready`` accepts an already-ready workflow). Do not simplify this back to relying
    on the edge without re-verifying that it fires for a ``goto`` entry.

    Recovery first (the database is the source of truth, the graph thread only a convenience that
    lives in this process's memory):

    * ``DESIGN_COMPLETE``: the Design is already stored (the process died between the two commits
      of this stage); nothing is generated again, only the readiness gate is left.
    * No graph thread (the process restarted since ``run-pm``): the service the node calls is
      called directly; it checks the state and the human approval itself.

    A gate failure leaves the workflow at ``DESIGN_COMPLETE`` (no ``FAILED`` transition).

    ``advance=False`` stops at ``DESIGN_COMPLETE`` so a person can look at the Design first (the
    optional design gate): nothing is moved on, and the caller runs
    ``DesignReadinessService.advance_to_ready`` once the design is approved. That run, and a
    revision (the workflow is ``DESIGN_RUNNING`` with a person's comment, see
    ``WorkflowService.get_design_revision_context``), call the service directly rather than the
    graph's ``run_design`` node: the stage must be sure nothing but this function decides whether
    the readiness gate runs.
    """
    graph = build_graph(deps, checkpointer)
    design_service = deps.design_service
    commit = deps.workflow_service.commit
    try:
        stored = design_service.stored_design_awaiting_gate(workflow_id)
        revision = deps.workflow_service.get_design_revision_context(workflow_id)
        if stored is not None:
            design_artefact_id, attempts = stored.artefact_id, 0
        elif revision is not None or not advance:
            context = deps.workflow_service.get_design_run_context(workflow_id)
            run = design_service.run(workflow_id, context.user_story_artefact_id, revision=revision)
            design_artefact_id, attempts = run.design_artefact.artefact_id, run.attempts
        elif has_started(graph, str(workflow_id)):
            result = graph.invoke(
                Command(update={"workflow_id": str(workflow_id)}, goto="run_design"),
                config=run_config(str(workflow_id)),
            )
            design_artefact_id = uuid.UUID(result["design_artefact_id"])
            attempts = result["design_attempts"]
        else:
            context = deps.workflow_service.get_design_run_context(workflow_id)
            run = design_service.run(workflow_id, context.user_story_artefact_id)
            design_artefact_id, attempts = run.design_artefact.artefact_id, run.attempts
    except (DesignReadinessCheckFailedError, DesignGenerationFailedError):
        commit()  # keep the failure the service recorded
        raise
    commit()
    if not advance:
        return DesignStageResult(design_artefact_id=design_artefact_id, attempts=attempts)

    try:
        deps.design_readiness_service.advance_to_ready(workflow_id)
    except (DesignReadinessCheckFailedError, DesignWorkflowError):
        commit()
        raise
    commit()
    return DesignStageResult(design_artefact_id=design_artefact_id, attempts=attempts)
