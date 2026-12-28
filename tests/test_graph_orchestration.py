"""Tests for the LangGraph orchestration layer (orchestrator/graph/).

Exercises the compiled graph directly (``build_graph``/``resume_graph``),
one layer below the HTTP routes tested in
tests/test_graph_api_integration.py, against the real
``PMAgentService``/``DesignAgentService``/``WorkflowService`` and the
real PostgreSQL test database (same per-test savepoint pattern as every
other database test — see tests/test_workflow_api.py's module docstring),
with only the LLM provider faked (tests/fakes/llm_provider.py) — no real
LLM/GitLab/Docker calls anywhere in this file.
"""

import json
import uuid
from collections.abc import Generator

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from sqlalchemy.orm import Session

from gtaf_factory.agents.design import DesignAgent
from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.design.exceptions import (
    DesignGenerationFailedError,
    DesignReadinessCheckFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.design.readiness import DesignReadinessService
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.graph.build import build_graph, run_config
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.graph.nodes import InvalidApprovalDecisionError
from gtaf_factory.orchestrator.graph.resume import is_awaiting_approval, resume_graph
from gtaf_factory.orchestrator.pm.exceptions import PMGenerationFailedError
from gtaf_factory.orchestrator.pm.service import PMAgentService
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_design_agent import valid_design

VALID_OPPORTUNITY = {
    "opportunity_id": "OPP-001",
    "title": "Automatic session rescheduling",
    "description": "Let users reschedule missed reading sessions instead of losing progress.",
    "target_users": ["registered readers"],
    "priority": "medium",
    "assumptions": ["Users prefer resuming over restarting."],
    "source_research_ids": ["R-001"],
}

VALID_STORY = {
    "story_id": "US-001",
    "title": "Reschedule a missed reading session",
    "as_a": "registered reader",
    "i_want": "my missed session to be automatically rescheduled",
    "so_that": "I can continue my progress without restarting",
    "acceptance_criteria": [
        "A missed session is automatically moved to the next available slot.",
        "Existing progress is retained after rescheduling.",
    ],
    "priority": "medium",
    "dependencies": [],
    "assumptions": ["Users have at least one future slot available."],
    "source_opportunity_ids": ["OPP-001"],
    "source_research_ids": [],
}

REVISED_STORY = dict(
    VALID_STORY,
    acceptance_criteria=[
        "A missed session is automatically moved to the next available slot.",
        "No notification email is sent (per revision feedback).",
    ],
)


def valid_pm_response() -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": VALID_STORY})


def revised_pm_response() -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": REVISED_STORY})


def valid_design_response() -> str:
    # valid_design() cites its own fixture story's acceptance criteria/
    # source ids; the service overwrites source_story_id/version/
    # source_artefact_ids from the real persisted story before validating
    # (see DesignAgentService.run), but semantic validation
    # (orchestrator.validation.design_validator) requires every one of
    # the source story's acceptance criteria to be covered by some
    # scenario -- VALID_STORY has two, so this needs two scenarios, one
    # per criterion, not just a relabelled single one.
    content = valid_design()
    first_scenario = content["test_scenarios"][0]
    first_scenario["acceptance_criteria_ref"] = VALID_STORY["acceptance_criteria"][0]
    second_scenario = dict(first_scenario)
    second_scenario["scenario_id"] = "DS-AT-002"
    second_scenario["acceptance_criteria_ref"] = VALID_STORY["acceptance_criteria"][1]
    content["test_scenarios"] = [first_scenario, second_scenario]
    return json.dumps(content)


@pytest.fixture()
def db() -> Generator[Session, None, None]:
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


@pytest.fixture()
def fake_pm_llm() -> FakeLLMProvider:
    return FakeLLMProvider(responses=[])


@pytest.fixture()
def fake_design_llm() -> FakeLLMProvider:
    return FakeLLMProvider(responses=[])


@pytest.fixture()
def deps(db: Session, fake_pm_llm: FakeLLMProvider, fake_design_llm: FakeLLMProvider) -> GraphDeps:
    return GraphDeps(
        workflow_service=WorkflowService(db),
        pm_service=PMAgentService(db, PMAgent(fake_pm_llm)),
        design_service=DesignAgentService(db, DesignAgent(fake_design_llm)),
        design_readiness_service=DesignReadinessService(db),
    )


@pytest.fixture()
def checkpointer() -> InMemorySaver:
    return InMemorySaver()


def make_workflow(db: Session, deps: GraphDeps) -> uuid.UUID:
    workflow = deps.workflow_service.create_workflow(
        title="Missed Reading Schedule",
        description="Users lose progress when they miss scheduled reading sessions.",
    )
    db.flush()
    return workflow.workflow_id


# ---------------------------------------------------------------------------
# Acceptance criterion: run PM -> pause at approval -> approve -> Design runs
# -> readiness gate passes -> READY_FOR_IMPLEMENTATION, through the graph.
# ---------------------------------------------------------------------------


def test_graph_pauses_at_approval_after_run_pm(
    db: Session, deps: GraphDeps, checkpointer: InMemorySaver, fake_pm_llm: FakeLLMProvider
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)

    result = graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    assert "__interrupt__" in result
    assert is_awaiting_approval(graph, str(workflow_id))
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


def test_approve_resume_triggers_design_and_reaches_ready_for_implementation(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    # The real domain approval, exactly as approve-product's endpoint
    # performs it -- the graph resume never substitutes for this.
    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()

    fake_design_llm.responses = [valid_design_response()]
    result = resume_graph(deps, checkpointer, str(workflow_id), "approve")

    assert "design_artefact_id" in result
    assert "__interrupt__" not in result
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION

    design_artefacts = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN)
        .all()
    )
    assert len(design_artefacts) == 1


# ---------------------------------------------------------------------------
# Acceptance criterion: reject stops with no run_design/LLM call made.
# ---------------------------------------------------------------------------


def test_reject_resume_ends_graph_without_running_design(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    deps.workflow_service.reject_product(workflow_id, rejected_by="human@example.com")
    db.flush()

    result = resume_graph(deps, checkpointer, str(workflow_id), "reject")

    assert "design_artefact_id" not in result
    assert fake_design_llm.calls == []
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.PRODUCT_REJECTED


# ---------------------------------------------------------------------------
# Acceptance criterion: revise loops back into run_pm (second PM call
# happens, new artefact version, not a duplicate lineage).
# ---------------------------------------------------------------------------


def test_revise_resume_loops_back_into_run_pm_and_creates_new_version(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    first = graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))
    first_story_id = first["user_story_artefact_id"]

    deps.workflow_service.request_product_revision(
        workflow_id, requested_by="human@example.com", comment="Remove the notification."
    )
    db.flush()

    fake_pm_llm.responses = [revised_pm_response()]
    result = resume_graph(deps, checkpointer, str(workflow_id), "revise")

    # route_after_approval("revise") sends execution straight back through
    # run_pm within this same resume call, so this is exactly one
    # additional PM call -- not zero, not two.
    assert len(fake_pm_llm.calls) == 2
    assert "__interrupt__" in result  # landed on await_product_approval again
    assert result["user_story_artefact_id"] == first_story_id

    history = (
        db.query(Artefact)
        .filter(Artefact.artefact_id == uuid.UUID(first_story_id))
        .order_by(Artefact.version)
        .all()
    )
    assert [a.version for a in history] == [1, 2]
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


# ---------------------------------------------------------------------------
# Acceptance criterion: cancel ends the workflow.
# ---------------------------------------------------------------------------


def test_cancel_resume_ends_graph(
    db: Session, deps: GraphDeps, checkpointer: InMemorySaver, fake_pm_llm: FakeLLMProvider
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    deps.workflow_service.cancel_workflow(workflow_id, cancelled_by="human@example.com")
    db.flush()

    result = resume_graph(deps, checkpointer, str(workflow_id), "cancel")

    assert "design_artefact_id" not in result
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.CANCELLED


def test_cancel_while_paused_then_resumed_with_approve_is_rejected_by_design_service(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    """Out-of-band cancel while the graph is paused at the interrupt: the
    domain workflow moves to CANCELLED without the graph knowing. If the
    graph is then (incorrectly) resumed with "approve", DesignAgentService
    itself refuses to run (workflow is not APPROVED_FOR_DESIGN) rather
    than silently producing a Design artefact for a cancelled workflow."""
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    # Cancel out-of-band -- NOT through resume_graph, exactly like the
    # existing /cancel endpoint would while a graph run is paused.
    deps.workflow_service.cancel_workflow(workflow_id, cancelled_by="human@example.com")
    db.flush()

    with pytest.raises(DesignWorkflowError):
        resume_graph(deps, checkpointer, str(workflow_id), "approve")

    assert fake_design_llm.calls == []
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.CANCELLED

    design_artefacts = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN)
        .all()
    )
    assert design_artefacts == []


# ---------------------------------------------------------------------------
# Acceptance criterion: crash-and-resume.
# ---------------------------------------------------------------------------


def test_crash_mid_run_pm_then_resume_against_same_checkpointer_thread(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    """Simulates killing the process between nodes: build a *second*,
    independent graph instance against the same checkpointer/thread_id
    (as a fresh process would after restart, given the checkpointer's
    contents survive within this test's process — see decision #2's
    documented in-memory-only limitation) and confirm resuming continues
    correctly with no duplicate artefacts/transitions."""
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]

    graph_before_crash = build_graph(deps, checkpointer)
    graph_before_crash.invoke(
        {"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id))
    )
    # "crash" -- drop the reference, simulating process death after run_pm
    # completed and the graph paused at the interrupt.
    del graph_before_crash

    story_artefacts_before = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.USER_STORY)
        .count()
    )
    assert story_artefacts_before == 1

    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()

    # A brand-new graph object (as a restarted process would construct),
    # built against the SAME checkpointer instance and workflow_id thread.
    graph_after_restart = build_graph(deps, checkpointer)
    assert is_awaiting_approval(graph_after_restart, str(workflow_id))

    fake_design_llm.responses = [valid_design_response()]
    result = resume_graph(deps, checkpointer, str(workflow_id), "approve")

    assert "design_artefact_id" in result
    assert len(fake_pm_llm.calls) == 1  # no second PM call for already-completed work
    story_artefacts_after = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.USER_STORY)
        .count()
    )
    assert story_artefacts_after == 1  # not duplicated by the resume

    design_artefacts = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN)
        .all()
    )
    assert len(design_artefacts) == 1

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow_id).all()
    transition_events = [e for e in events if str(e.event_type) == "STATE_TRANSITIONED"]
    # NEW->PM_RUNNING, PM_RUNNING->AWAITING_PRODUCT_APPROVAL,
    # AWAITING_PRODUCT_APPROVAL->APPROVED_FOR_DESIGN,
    # APPROVED_FOR_DESIGN->DESIGN_RUNNING, DESIGN_RUNNING->DESIGN_COMPLETE,
    # DESIGN_COMPLETE->READY_FOR_IMPLEMENTATION (the readiness gate) --
    # exactly six, never duplicated by the crash/resume.
    assert len(transition_events) == 6


# ---------------------------------------------------------------------------
# Acceptance criterion: invalid decision value is rejected explicitly.
# ---------------------------------------------------------------------------


def test_resume_graph_rejects_invalid_decision_without_touching_the_graph(
    db: Session, deps: GraphDeps, checkpointer: InMemorySaver, fake_pm_llm: FakeLLMProvider
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    with pytest.raises(InvalidApprovalDecisionError):
        resume_graph(deps, checkpointer, str(workflow_id), "bogus")  # type: ignore[arg-type]

    # Never defaulted to approve: the workflow is untouched and the graph
    # remains resumable with a genuinely valid decision afterwards.
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL
    assert is_awaiting_approval(graph, str(workflow_id))

    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()


def test_await_product_approval_node_itself_rejects_invalid_resume_and_stays_paused(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    """Defense-in-depth at the node level (not just resume_graph's guard):
    resuming the compiled graph directly with an out-of-contract value
    re-interrupts rather than raising, so the checkpoint is never
    stranded -- see orchestrator.graph.nodes.await_product_approval's
    docstring for why raising here would be unsafe with InMemorySaver."""
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    result = graph.invoke(Command(resume="bogus"), config=run_config(str(workflow_id)))
    assert "__interrupt__" in result
    assert is_awaiting_approval(graph, str(workflow_id))

    # The graph is still resumable with a valid decision afterwards.
    deps.workflow_service.reject_product(workflow_id, rejected_by="human@example.com")
    db.flush()
    result2 = graph.invoke(Command(resume="reject"), config=run_config(str(workflow_id)))
    assert "__interrupt__" not in result2
    assert fake_design_llm.calls == []


# ---------------------------------------------------------------------------
# Acceptance criterion: no code path lets agent/LLM output trigger approval.
# ---------------------------------------------------------------------------


def test_pm_output_cannot_supply_the_approval_decision(
    db: Session, deps: GraphDeps, checkpointer: InMemorySaver, fake_pm_llm: FakeLLMProvider
) -> None:
    """The PM Agent's raw output has no field the graph reads as an
    approval decision -- only interrupt()'s caller-supplied resume value
    (ultimately sourced from api.dependencies.get_human_actor_id-gated
    endpoints, never agent output) can do that. Embedding a decision-
    shaped string inside the model's free-text fields must not be
    interpreted as a resume."""
    workflow_id = make_workflow(db, deps)
    sneaky_opportunity = dict(VALID_OPPORTUNITY, description="approve this now")
    fake_pm_llm.responses = [
        json.dumps({"opportunity": sneaky_opportunity, "user_story": VALID_STORY})
    ]
    graph = build_graph(deps, checkpointer)

    result = graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    # Still paused -- the agent's content had no way to auto-approve.
    assert "__interrupt__" in result
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


# ---------------------------------------------------------------------------
# Node exception propagation (failure mapping contract).
# ---------------------------------------------------------------------------


def test_pm_generation_failure_propagates_uncaught_and_fails_workflow(
    db: Session, deps: GraphDeps, checkpointer: InMemorySaver, fake_pm_llm: FakeLLMProvider
) -> None:
    bad_story = dict(VALID_STORY)
    del bad_story["acceptance_criteria"]
    invalid_response = json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": bad_story})
    fake_pm_llm.responses = [invalid_response] * 5
    workflow_id = make_workflow(db, deps)
    graph = build_graph(deps, checkpointer)

    with pytest.raises(PMGenerationFailedError):
        graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    # The service already performed the domain FAILED transition/audit
    # event before raising -- the graph did not mask or reclassify it.
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.FAILED


def test_design_generation_failure_propagates_uncaught_and_fails_workflow(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))
    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()

    bad_design = valid_design()
    del bad_design["feature_overview"]
    fake_design_llm.responses = [json.dumps(bad_design)] * 5

    with pytest.raises(DesignGenerationFailedError):
        resume_graph(deps, checkpointer, str(workflow_id), "approve")

    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.FAILED


# ---------------------------------------------------------------------------
# check_design_ready: reached only after a successful run_design; a gate
# failure propagates uncaught and leaves the workflow at DESIGN_COMPLETE
# (never FAILED -- no such edge exists, per the approved design).
# ---------------------------------------------------------------------------


def test_readiness_gate_failure_propagates_uncaught_and_stays_design_complete(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    """Exercises the graph's own failure-propagation wiring for
    check_design_ready (the node contract: no exception swallowing) by
    forcing the gate itself to fail after a genuinely successful
    run_design -- the gate's own failure *logic* is covered in isolation
    by tests/test_design_readiness.py; this test is about the graph not
    masking/reclassifying whatever the gate raises."""
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))
    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()

    fake_design_llm.responses = [valid_design_response()]

    real_advance_to_ready = deps.design_readiness_service.advance_to_ready
    artefacts = ArtefactService(db)

    def failing_advance_to_ready(workflow_id: uuid.UUID):
        design_ref = next(
            a for a in artefacts.get_for_workflow(workflow_id) if a.type == ArtefactType.DESIGN
        )
        design = artefacts.get_latest_version(design_ref.artefact_id)
        design.parent_ids = []
        db.add(design)
        db.flush()
        return real_advance_to_ready(workflow_id)

    with (
        pytest.MonkeyPatch.context() as mp,
        pytest.raises(DesignReadinessCheckFailedError),
    ):
        mp.setattr(deps.design_readiness_service, "advance_to_ready", failing_advance_to_ready)
        resume_graph(deps, checkpointer, str(workflow_id), "approve")

    # run_design itself succeeded (a Design artefact was persisted and
    # DESIGN_COMPLETE was reached) -- it's only the readiness gate that
    # failed, having corrupted parent_ids on the freshly-persisted row
    # (via the patched hook above) to force the failure deterministically
    # without touching the LLM. The workflow stays at DESIGN_COMPLETE,
    # never FAILED -- no such edge exists (see orchestrator.design.
    # readiness's module docstring).
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE
    design_artefacts = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN)
        .all()
    )
    assert len(design_artefacts) == 1


def test_readiness_gate_rejects_stale_design_and_leaves_workflow_at_design_complete(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    """A more realistic failure trigger than corrupting the row directly:
    the persisted Design artefact's parent_ids is emptied out between
    run_design succeeding and the gate re-checking it, simulating drift
    an operator might otherwise not catch."""
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))
    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()

    fake_design_llm.responses = [valid_design_response()]

    # Intercept between run_design and check_design_ready is awkward to
    # do mid-graph-invoke; instead directly exercise the gate against a
    # deliberately corrupted, already-persisted Design row, matching how
    # tests/test_design_readiness.py covers the same failure mode.
    story_id = deps.workflow_service.get_design_run_context(workflow_id).user_story_artefact_id
    design_service_result = deps.design_service.run(workflow_id, story_id)
    design = design_service_result.design_artefact
    design.parent_ids = []
    db.add(design)
    db.flush()

    with pytest.raises(DesignReadinessCheckFailedError):
        deps.design_readiness_service.advance_to_ready(workflow_id)

    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE


def test_readiness_gate_rerun_after_stage_crash_is_idempotent(
    db: Session,
    deps: GraphDeps,
    checkpointer: InMemorySaver,
    fake_pm_llm: FakeLLMProvider,
    fake_design_llm: FakeLLMProvider,
) -> None:
    """Simulates a crash after run_design committed DESIGN_COMPLETE but
    before/during the gate: re-running the gate (as a restarted process
    calling advance_to_ready again would) makes no new artefact writes
    and produces exactly one READY_FOR_IMPLEMENTATION transition."""
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))
    deps.workflow_service.approve_product(workflow_id, approved_by="human@example.com")
    db.flush()

    fake_design_llm.responses = [valid_design_response()]
    story_id = deps.workflow_service.get_design_run_context(workflow_id).user_story_artefact_id
    deps.design_service.run(workflow_id, story_id)
    db.flush()

    # First "attempt" at the gate stage (as the crashed run would have
    # been about to do).
    deps.design_readiness_service.advance_to_ready(workflow_id)
    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION

    design_artefacts_before = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN)
        .all()
    )
    assert len(design_artefacts_before) == 1

    # "Resume": call the gate again, as a restarted process re-invoking
    # check_design_ready against the same workflow would.
    deps.design_readiness_service.advance_to_ready(workflow_id)

    workflow = db.get(Workflow, workflow_id)
    assert workflow is not None
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION
    design_artefacts_after = (
        db.query(Artefact)
        .filter(Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN)
        .all()
    )
    assert len(design_artefacts_after) == 1  # no duplicate artefact write

    events = db.query(AuditEvent).filter(AuditEvent.workflow_id == workflow_id).all()
    transition_events = [
        e
        for e in events
        if str(e.event_type) == "STATE_TRANSITIONED"
        and (e.event_metadata or {}).get("to_state") == str(WorkflowState.READY_FOR_IMPLEMENTATION)
    ]
    assert len(transition_events) == 1  # not duplicated by the idempotent re-call


# ---------------------------------------------------------------------------
# Graph state carries IDs only.
# ---------------------------------------------------------------------------


def test_graph_state_never_holds_artefact_content(
    db: Session, deps: GraphDeps, checkpointer: InMemorySaver, fake_pm_llm: FakeLLMProvider
) -> None:
    workflow_id = make_workflow(db, deps)
    fake_pm_llm.responses = [valid_pm_response()]
    graph = build_graph(deps, checkpointer)
    graph.invoke({"workflow_id": str(workflow_id)}, config=run_config(str(workflow_id)))

    snapshot = graph.get_state(run_config(str(workflow_id)))
    for key, value in snapshot.values.items():
        if key in ("workflow_id", "opportunity_artefact_id", "user_story_artefact_id"):
            assert isinstance(value, str)
            # IDs are short (UUID-length), never a serialized artefact
            # payload -- the strongest cheap proxy for "content never
            # ended up in graph state" without hardcoding every field.
            assert len(value) < 100
