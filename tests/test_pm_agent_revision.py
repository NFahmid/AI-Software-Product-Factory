"""Tests for the PM Agent's revision path:

    AWAITING_PRODUCT_APPROVAL -> PM_RUNNING -> new artefact VERSION
        -> AWAITING_PRODUCT_APPROVAL

Runs against the real PostgreSQL database (same fixture pattern as
tests/test_pm_agent_service.py), with FakeLLMProvider standing in for
the LLM so no test makes a live call.
"""

import json
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.agents.pm.input import PMRevisionContext, ProblemStatementInput
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.pm.exceptions import InvalidWorkflowStateError
from gtaf_factory.orchestrator.pm.service import PMAgentService
from tests.fakes.llm_provider import FakeLLMProvider

ORIGINAL_OPPORTUNITY: dict[str, object] = {
    "opportunity_id": "OPP-001",
    "title": "Automatic session rescheduling",
    "description": "Let users reschedule missed reading sessions instead of losing progress.",
    "target_users": ["registered readers"],
    "priority": "medium",
    "assumptions": ["Users prefer resuming over restarting."],
    "source_research_ids": ["R-001"],
}

ORIGINAL_STORY: dict[str, object] = {
    "story_id": "US-001",
    "title": "Reschedule a missed reading session",
    "as_a": "registered reader",
    "i_want": "my missed session to be automatically rescheduled",
    "so_that": "I can continue my progress without restarting",
    "acceptance_criteria": [
        "A missed session is automatically moved to the next available slot.",
    ],
    "priority": "medium",
    "dependencies": [],
    "assumptions": ["Users have at least one future slot available."],
    "source_opportunity_ids": ["OPP-001"],
    "source_research_ids": ["R-001"],
}

REVISED_OPPORTUNITY = dict(ORIGINAL_OPPORTUNITY, title="Narrower: only reschedule, no notification")
REVISED_STORY = dict(
    ORIGINAL_STORY,
    acceptance_criteria=[
        "A missed session is automatically moved to the next available slot.",
        "No notification is sent (per revision feedback).",
    ],
)


def original_response() -> str:
    return json.dumps({"opportunity": ORIGINAL_OPPORTUNITY, "user_story": ORIGINAL_STORY})


def revised_response() -> str:
    return json.dumps({"opportunity": REVISED_OPPORTUNITY, "user_story": REVISED_STORY})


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
def artefacts(db: Session) -> ArtefactService:
    return ArtefactService(db)


@pytest.fixture()
def audit(db: Session) -> AuditService:
    return AuditService(db)


def make_workflow(db: Session, **overrides) -> Workflow:
    defaults = {"name": "Revision test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    return workflow


def make_problem_statement_artefact(db: Session, artefacts: ArtefactService, workflow: Workflow):
    return artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={
            "title": "Users miss reading sessions",
            "description": "Users report losing streak progress after a missed session.",
            "source": "human",
            "context": None,
        },
        produced_by="human",
    )


def make_service(
    db: Session, responses: list[str | Exception]
) -> tuple[PMAgentService, FakeLLMProvider]:
    fake = FakeLLMProvider(responses=responses)
    agent = PMAgent(fake)
    service = PMAgentService(db, agent, config=Settings(pm_max_validation_retries=0))
    return service, fake


def run_first_pass(db: Session, artefacts: ArtefactService, workflow: Workflow):
    """Get a workflow to AWAITING_PRODUCT_APPROVAL with a real first-pass result."""
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, _ = make_service(db, [original_response()])
    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )
    return research, result


# ---------------------------------------------------------------------------
# Revision produces a new VERSION of the existing lineages, not new lineages
# ---------------------------------------------------------------------------


def test_revision_creates_new_version_of_same_opportunity_lineage(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research, first_result = run_first_pass(db, artefacts, workflow)

    # Simulate WorkflowService.request_product_revision's transition.
    from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
    from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine

    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])
    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    revision_service, _ = make_service(db, [revised_response()])
    revision_result = revision_service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
        revision=PMRevisionContext(
            previous_opportunity=first_result.opportunity_artefact.content,
            previous_user_story=first_result.user_story_artefact.content,
            revision_comment="Narrow the story to rescheduling only.",
        ),
        previous_opportunity_artefact_id=first_result.opportunity_artefact.artefact_id,
        previous_user_story_artefact_id=first_result.user_story_artefact.artefact_id,
    )

    # Same lineage (artefact_id), higher version number.
    assert (
        revision_result.opportunity_artefact.artefact_id
        == first_result.opportunity_artefact.artefact_id
    )
    assert (
        revision_result.opportunity_artefact.version
        == first_result.opportunity_artefact.version + 1
    )
    assert (
        revision_result.user_story_artefact.artefact_id
        == first_result.user_story_artefact.artefact_id
    )
    assert (
        revision_result.user_story_artefact.version == first_result.user_story_artefact.version + 1
    )


def test_revision_preserves_previous_version_content(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research, first_result = run_first_pass(db, artefacts, workflow)

    from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
    from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine

    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])
    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    revision_service, _ = make_service(db, [revised_response()])
    revision_service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
        revision=PMRevisionContext(
            previous_opportunity=first_result.opportunity_artefact.content,
            previous_user_story=first_result.user_story_artefact.content,
            revision_comment="Narrow the story to rescheduling only.",
        ),
        previous_opportunity_artefact_id=first_result.opportunity_artefact.artefact_id,
        previous_user_story_artefact_id=first_result.user_story_artefact.artefact_id,
    )

    # The original v1 row is still queryable, untouched.
    v1 = artefacts.get_version(first_result.user_story_artefact.artefact_id, 1)
    assert v1.content["acceptance_criteria"] == ORIGINAL_STORY["acceptance_criteria"]

    history = artefacts.get_history(first_result.user_story_artefact.artefact_id)
    assert [a.version for a in history] == [1, 2]


def test_revision_feedback_reaches_the_agent(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    research, first_result = run_first_pass(db, artefacts, workflow)

    from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
    from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine

    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])
    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    revision_service, fake = make_service(db, [revised_response()])
    revision_service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
        revision=PMRevisionContext(
            previous_opportunity=first_result.opportunity_artefact.content,
            previous_user_story=first_result.user_story_artefact.content,
            revision_comment="Narrow the story to rescheduling only.",
        ),
        previous_opportunity_artefact_id=first_result.opportunity_artefact.artefact_id,
        previous_user_story_artefact_id=first_result.user_story_artefact.artefact_id,
    )

    [messages] = fake.calls
    revision_turn = next(m for m in messages if "Revision requested" in m.content)
    assert "Narrow the story to rescheduling only." in revision_turn.content
    assert str(ORIGINAL_STORY["story_id"]) in revision_turn.content


def test_revision_run_transitions_back_to_awaiting_approval(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research, first_result = run_first_pass(db, artefacts, workflow)

    from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
    from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine

    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])
    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    revision_service, _ = make_service(db, [revised_response()])
    revision_service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
        revision=PMRevisionContext(
            previous_opportunity=first_result.opportunity_artefact.content,
            previous_user_story=first_result.user_story_artefact.content,
            revision_comment="Narrow it.",
        ),
        previous_opportunity_artefact_id=first_result.opportunity_artefact.artefact_id,
        previous_user_story_artefact_id=first_result.user_story_artefact.artefact_id,
    )

    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


def test_revision_run_requires_all_three_revision_args_together(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research, first_result = run_first_pass(db, artefacts, workflow)
    service, _ = make_service(db, [revised_response()])

    with pytest.raises(ValueError):
        service.run(
            workflow.workflow_id,
            ProblemStatementInput(title="t", description="d"),
            research_artefact_id=research.artefact_id,
            revision=PMRevisionContext(
                previous_opportunity=first_result.opportunity_artefact.content,
                previous_user_story=first_result.user_story_artefact.content,
                revision_comment="x",
            ),
            previous_opportunity_artefact_id=first_result.opportunity_artefact.artefact_id,
            # previous_user_story_artefact_id intentionally omitted
        )


def test_run_rejects_revision_args_from_new_workflow_state(
    db: Session, artefacts: ArtefactService
) -> None:
    """A revision run must not be accepted against a workflow still at NEW."""
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, _ = make_service(db, [revised_response()])

    with pytest.raises(InvalidWorkflowStateError):
        service.run(
            workflow.workflow_id,
            ProblemStatementInput(title="t", description="d"),
            research_artefact_id=research.artefact_id,
            revision=PMRevisionContext(
                previous_opportunity=ORIGINAL_OPPORTUNITY,
                previous_user_story=ORIGINAL_STORY,
                revision_comment="x",
            ),
            # Any id works here -- the workflow-state check fires first.
            previous_opportunity_artefact_id=research.artefact_id,
            previous_user_story_artefact_id=research.artefact_id,
        )


def test_revision_execution_is_logged(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    research, first_result = run_first_pass(db, artefacts, workflow)

    from gtaf_factory.orchestrator.state_machine.audit import make_audit_listener
    from gtaf_factory.orchestrator.state_machine.machine import WorkflowStateMachine

    machine = WorkflowStateMachine(listeners=[make_audit_listener(db)])
    machine.transition(db, workflow, WorkflowState.PM_RUNNING)

    revision_service, _ = make_service(db, [revised_response()])
    revision_service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
        revision=PMRevisionContext(
            previous_opportunity=first_result.opportunity_artefact.content,
            previous_user_story=first_result.user_story_artefact.content,
            revision_comment="Narrow it.",
        ),
        previous_opportunity_artefact_id=first_result.opportunity_artefact.artefact_id,
        previous_user_story_artefact_id=first_result.user_story_artefact.artefact_id,
    )

    events = audit.list_for_workflow(workflow.workflow_id)
    event_types = [e.event_type for e in events]
    # Two full AGENT_EXECUTION_STARTED/COMPLETED cycles: first pass + revision.
    assert event_types.count(AuditEventType.AGENT_EXECUTION_STARTED) == 2
    assert event_types.count(AuditEventType.AGENT_EXECUTION_COMPLETED) == 2
