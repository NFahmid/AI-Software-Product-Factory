"""Tests for ``gtaf_factory.orchestrator.pm.service.PMAgentService`` — the full
Input -> PMAgent -> Validation -> Artefact Store flow. Runs against the real PostgreSQL database (same fixture
pattern as tests/test_artefact_service.py / tests/test_validation.py),
with FakeLLMProvider standing in for the LLM so no test makes a live call.
"""

import json
import uuid
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.agents.pm.input import ProblemStatementInput, ResearchArtefactInput
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.integrations.llm.exceptions import LLMEmptyResponseError
from gtaf_factory.integrations.llm.types import LLMRole
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.pm.exceptions import (
    InvalidWorkflowStateError,
    PMGenerationFailedError,
)
from gtaf_factory.orchestrator.pm.service import PMAgentService
from tests.fakes.llm_provider import FakeLLMProvider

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
    "source_research_ids": ["R-001"],
}


def valid_pm_response() -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": VALID_STORY})


def invalid_pm_response_missing_field() -> str:
    bad_story = dict(VALID_STORY)
    del bad_story["acceptance_criteria"]
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": bad_story})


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
    defaults = {"name": "PM test workflow", "created_by": "developer@example.com"}
    defaults.update(overrides)
    workflow = Workflow(**defaults)
    db.add(workflow)
    db.flush()
    return workflow


def make_problem_statement_artefact(db: Session, artefacts: ArtefactService, workflow: Workflow):
    """Mirrors WorkflowService.create_workflow's initial RESEARCH-typed artefact."""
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


def make_service(db: Session, responses: list[str | Exception], **config_overrides) -> tuple:
    fake = FakeLLMProvider(responses=responses)
    agent = PMAgent(fake)
    config = Settings(
        pm_max_validation_retries=config_overrides.get("pm_max_validation_retries", 2)
    )
    service = PMAgentService(db, agent, config=config, sleep=lambda _seconds: None)
    return service, fake


# ---------------------------------------------------------------------------
# Test 1 — Valid problem -> valid output
# ---------------------------------------------------------------------------


def test_valid_problem_statement_produces_valid_artefacts(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, _ = make_service(db, [valid_pm_response()])

    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(
            title="Users miss reading sessions",
            description="Users report losing streak progress after a missed session.",
        ),
        research_artefact_id=research.artefact_id,
    )

    assert result.opportunity_artefact.type == ArtefactType.PRODUCT_OPPORTUNITY
    assert result.user_story_artefact.type == ArtefactType.USER_STORY
    assert result.user_story_artefact.content["priority"] == "medium"
    assert result.user_story_artefact.content["acceptance_criteria"]
    assert result.attempts == 1

    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


# ---------------------------------------------------------------------------
# Test 2 — Research input retains the research reference
# ---------------------------------------------------------------------------


def test_research_input_retains_research_reference(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={
            "research_id": "R-001",
            "problem": "Users miss reading sessions and lose progress.",
            "evidence": ["73% of users miss at least one session per month."],
            "affected_users": ["registered readers"],
            "confidence": "high",
            "opportunities": [],
            "source_references": [{"description": "Support ticket analysis", "url": None}],
        },
        produced_by="human",
    )
    service, fake = make_service(db, [valid_pm_response()])

    result = service.run(
        workflow.workflow_id,
        ResearchArtefactInput(
            research_id="R-001",
            problem="Users miss reading sessions and lose progress.",
            evidence=["73% of users miss at least one session per month."],
            affected_users=["registered readers"],
            confidence="high",
        ),
        research_artefact_id=research.artefact_id,
    )

    assert result.opportunity_artefact.content["source_research_ids"] == [str(research.artefact_id)]
    assert result.user_story_artefact.content["source_research_ids"] == [str(research.artefact_id)]
    # The prompt sent to the model must have carried the research id/evidence through.
    [first_call] = [fake.calls[0]]
    assert "R-001" in first_call[1].content
    assert "73% of users miss at least one session" in first_call[1].content


# ---------------------------------------------------------------------------
# Test 3 — Unsupported need: PM must not fabricate evidence/requirements
# ---------------------------------------------------------------------------


def test_prompt_instructs_against_fabricating_unsupported_needs(
    db: Session, artefacts: ArtefactService
) -> None:
    """The input establishes no specific customer need; the prompt sent to the
    model must explicitly forbid inventing one, and must not itself assert
    an unsupported need on the model's behalf."""
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(db, [valid_pm_response()])

    vague_input = ProblemStatementInput(
        title="Something feels off", description="Not sure what, but engagement seems lower."
    )
    service.run(workflow.workflow_id, vague_input, research_artefact_id=research.artefact_id)

    system_prompt = fake.calls[0][0].content
    assert "Do not invent unsupported customer needs or evidence" in system_prompt
    assert "Never manufacture customer pain" in system_prompt
    user_turn = fake.calls[0][1].content
    # The framed input must contain exactly what was given, no invented persona/need.
    assert "Not sure what, but engagement seems lower." in user_turn


# ---------------------------------------------------------------------------
# Test 4 — Problem vs solution
# ---------------------------------------------------------------------------


def test_prompt_separates_problem_from_solution(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(db, [valid_pm_response()])

    service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    system_prompt = fake.calls[0][0].content
    assert "Problem: What is going wrong" in system_prompt
    assert "Opportunity: What product capability" in system_prompt
    assert "Do not jump directly from a vague problem statement" in system_prompt


# ---------------------------------------------------------------------------
# Test 5 — Invalid model output is rejected, not silently stored
# ---------------------------------------------------------------------------


def test_invalid_model_output_exhausts_retries_and_fails(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, _ = make_service(
        db,
        [invalid_pm_response_missing_field()] * 3,
        pm_max_validation_retries=2,
    )

    with pytest.raises(PMGenerationFailedError) as exc_info:
        service.run(
            workflow.workflow_id,
            ProblemStatementInput(title="t", description="d"),
            research_artefact_id=research.artefact_id,
        )

    assert exc_info.value.attempts == 3
    assert exc_info.value.user_story_errors is not None
    assert any(e.path == "acceptance_criteria" for e in exc_info.value.user_story_errors.errors)

    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.FAILED
    # No user-story artefact was persisted from the invalid attempts.
    stored = artefacts.get_for_workflow(workflow.workflow_id)
    assert not any(a.type == ArtefactType.USER_STORY for a in stored)


# ---------------------------------------------------------------------------
# Test 6 — Invalid research reference is rejected by reference validation
# ---------------------------------------------------------------------------


def test_unresolvable_opportunity_reference_is_rejected_by_validator(
    db: Session, artefacts: ArtefactService
) -> None:
    """A user story citing an opportunity id with no matching artefact must
    be rejected by reference validation — the same ``ArtefactValidator``
    call ``PMAgentService`` makes before ever persisting a story, proving
    the PM Agent cannot silently store an unresolvable reference."""
    from gtaf_factory.orchestrator.validation import ArtefactValidator, ValidationContext

    unresolvable_story = dict(VALID_STORY)
    unresolvable_story["source_opportunity_ids"] = [str(uuid.uuid4())]

    result = ArtefactValidator().validate(
        ArtefactType.USER_STORY,
        unresolvable_story,
        ValidationContext(artefact_repository=artefacts),
    )

    assert result.valid is False
    assert result.errors[0].code.value == "invalid_reference"
    assert result.errors[0].path == "source_opportunity_ids[0]"


def test_service_never_lets_a_hallucinated_research_id_through(
    db: Session, artefacts: ArtefactService
) -> None:
    """Even if the model echoes back a research id other than the one it
    was given, the persisted artefacts must cite only the real,
    already-persisted research artefact — never an invented id."""
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)

    hallucinated_opportunity = dict(VALID_OPPORTUNITY)
    hallucinated_opportunity["source_research_ids"] = ["R-999"]
    hallucinated_story = dict(VALID_STORY)
    hallucinated_story["source_research_ids"] = ["R-999"]

    response = json.dumps(
        {"opportunity": hallucinated_opportunity, "user_story": hallucinated_story}
    )
    service, _ = make_service(db, [response])

    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    assert result.opportunity_artefact.content["source_research_ids"] == [str(research.artefact_id)]
    assert result.user_story_artefact.content["source_research_ids"] == [str(research.artefact_id)]
    assert "R-999" not in result.opportunity_artefact.content["source_research_ids"]


# ---------------------------------------------------------------------------
# Test 7 — Retry: attempt 1 invalid, attempt 2 valid
# ---------------------------------------------------------------------------


def test_recovers_after_one_invalid_attempt(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(
        db,
        [invalid_pm_response_missing_field(), valid_pm_response()],
        pm_max_validation_retries=2,
    )

    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    assert result.attempts == 2
    # The second call replays the rejected answer, then the correction feedback.
    assert len(fake.calls) == 2
    second_call_messages = fake.calls[1]
    assert len(second_call_messages) == 4
    assert second_call_messages[2].role == LLMRole.ASSISTANT
    assert second_call_messages[2].content == invalid_pm_response_missing_field()
    assert second_call_messages[3].role == LLMRole.USER
    assert "acceptance_criteria" in second_call_messages[3].content

    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


def test_prompt_compliant_empty_research_ids_pass_on_first_attempt(
    db: Session, artefacts: ArtefactService
) -> None:
    """Regression: a problem-statement prompt tells the model to return
    ``source_research_ids: []``; the Opportunity schema requires one entry.
    The service must fill in the real research id before validating, so a
    model that follows the prompt is not rejected."""
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    compliant = {
        "opportunity": {**VALID_OPPORTUNITY, "source_research_ids": []},
        "user_story": {**VALID_STORY, "source_research_ids": []},
    }
    service, fake = make_service(db, [json.dumps(compliant)])

    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    assert result.attempts == 1
    assert len(fake.calls) == 1
    assert result.opportunity_artefact.content["source_research_ids"] == [str(research.artefact_id)]
    assert result.user_story_artefact.content["source_research_ids"] == [str(research.artefact_id)]


def test_provider_error_fails_execution_and_pauses_workflow(
    db: Session, artefacts: ArtefactService
) -> None:
    """Regression: a provider failure (e.g. an empty completion) used to escape
    as an unhandled error, leaving the workflow stuck in PM_RUNNING."""
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    # An empty completion is transient: it is retried under the LLM_API_ERROR policy (3 attempts).
    service, fake = make_service(db, [LLMEmptyResponseError("empty completion")] * 3)

    with pytest.raises(PMGenerationFailedError, match="provider call failed"):
        service.run(
            workflow.workflow_id,
            ProblemStatementInput(title="t", description="d"),
            research_artefact_id=research.artefact_id,
        )

    assert len(fake.calls) == 3
    db.refresh(workflow)
    # A temporary provider failure pauses the run in PM_RUNNING (resumable), never FAILED.
    assert workflow.current_state == WorkflowState.PM_RUNNING
    execution = db.query(AgentExecution).filter_by(workflow_id=workflow.workflow_id).one()
    assert execution.status == AgentExecutionStatus.FAILED
    assert execution.retry_count == 2


# ---------------------------------------------------------------------------
# Test 8 — MVP scope: broad problem still yields exactly one opportunity/story
# ---------------------------------------------------------------------------


def test_broad_problem_still_yields_single_focused_story(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(db, [valid_pm_response()])

    broad_input = ProblemStatementInput(
        title="Our whole onboarding experience needs work",
        description=(
            "Users struggle across signup, first login, profile setup, "
            "notifications, and the dashboard — everything feels disjointed."
        ),
    )
    result = service.run(
        workflow.workflow_id, broad_input, research_artefact_id=research.artefact_id
    )

    # Regardless of how broad the input is, the service persists exactly
    # one opportunity and one user story per run (schema/service
    # contract), and the prompt explicitly instructs narrowing scope.
    stored = artefacts.get_for_workflow(workflow.workflow_id)
    assert sum(1 for a in stored if a.type == ArtefactType.PRODUCT_OPPORTUNITY) == 1
    assert sum(1 for a in stored if a.type == ArtefactType.USER_STORY) == 1
    system_prompt = fake.calls[0][0].content
    assert "MVP scope discipline" in system_prompt
    assert "smallest useful slice" in system_prompt
    assert result.attempts == 1


# ---------------------------------------------------------------------------
# Test 9 — Execution logging
# ---------------------------------------------------------------------------


def test_execution_metadata_is_recorded(db: Session, artefacts: ArtefactService) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(db, [valid_pm_response()])

    service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    executions = (
        db.query(
            __import__(
                "gtaf_factory.database.models.agent_execution", fromlist=["AgentExecution"]
            ).AgentExecution
        )
        .filter_by(workflow_id=workflow.workflow_id)
        .all()
    )
    assert len(executions) == 1
    execution = executions[0]
    assert execution.agent_type == "product_manager"
    assert execution.status == AgentExecutionStatus.SUCCEEDED
    assert execution.model is not None
    assert execution.provider is not None
    assert execution.started_at is not None
    assert execution.completed_at is not None
    assert execution.input_tokens == fake.input_tokens
    assert execution.output_tokens == fake.output_tokens
    assert execution.output_artefact_ids is not None
    assert len(execution.output_artefact_ids) == 2


def test_audit_events_are_recorded_for_pm_run(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, _ = make_service(db, [valid_pm_response()])

    service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    events = audit.list_for_workflow(workflow.workflow_id)
    event_types = {e.event_type for e in events}
    assert AuditEventType.AGENT_EXECUTION_STARTED in event_types
    assert AuditEventType.AGENT_EXECUTION_COMPLETED in event_types
    assert AuditEventType.ARTEFACT_CREATED in event_types
    assert AuditEventType.STATE_TRANSITIONED in event_types


def test_failed_run_records_agent_execution_failed_event(
    db: Session, artefacts: ArtefactService, audit: AuditService
) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, _ = make_service(
        db, [invalid_pm_response_missing_field()], pm_max_validation_retries=0
    )

    with pytest.raises(PMGenerationFailedError):
        service.run(
            workflow.workflow_id,
            ProblemStatementInput(title="t", description="d"),
            research_artefact_id=research.artefact_id,
        )

    events = audit.list_for_workflow(workflow.workflow_id)
    event_types = {e.event_type for e in events}
    assert AuditEventType.AGENT_EXECUTION_FAILED in event_types


# ---------------------------------------------------------------------------
# Workflow-state guard
# ---------------------------------------------------------------------------


def test_run_rejects_a_workflow_not_ready_for_pm(db: Session, artefacts: ArtefactService) -> None:
    """The PM Agent must not run against a workflow already past PM_RUNNING
    (e.g. already awaiting approval) — running it twice must not silently
    overwrite or duplicate the backlog."""
    workflow = make_workflow(db, current_state=WorkflowState.AWAITING_PRODUCT_APPROVAL)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(db, [valid_pm_response()])

    with pytest.raises(InvalidWorkflowStateError):
        service.run(
            workflow.workflow_id,
            ProblemStatementInput(title="t", description="d"),
            research_artefact_id=research.artefact_id,
        )

    assert fake.calls == []
    db.refresh(workflow)
    assert workflow.current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


def test_cost_reported_by_the_provider_is_recorded_on_the_execution(
    db: Session, artefacts: ArtefactService
) -> None:
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service, fake = make_service(db, [valid_pm_response()])
    fake.estimated_cost_usd = 0.00456

    service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="t", description="d"),
        research_artefact_id=research.artefact_id,
    )

    execution = workflow.agent_executions[0]
    assert float(execution.estimated_cost) == pytest.approx(0.00456)
    assert execution.input_tokens == 42
