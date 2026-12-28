"""Database-backed tests for Design Agent orchestration."""

import json
import uuid
from collections.abc import Generator

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.design import DesignAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.integrations.llm.types import LLMRole
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.design.exceptions import (
    DesignGenerationFailedError,
    DesignWorkflowError,
)
from gtaf_factory.orchestrator.design.service import DesignAgentService
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_design_agent import STORY, valid_design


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


def make_workflow(db: Session, state: WorkflowState) -> Workflow:
    workflow = Workflow(name="Design test workflow", created_by="human")
    db.add(workflow)
    db.flush()
    if state != WorkflowState.NEW:
        workflow.current_state = state
        db.flush()
    return workflow


def make_story(db: Session, workflow: Workflow):
    return ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content=STORY,
        produced_by="product_manager",
    )


def approve(workflow: Workflow, db: Session) -> None:
    db.add(
        Approval(
            workflow_id=workflow.workflow_id,
            approval_type=ApprovalType.PRODUCT_APPROVAL,
            decision=ApprovalDecision.APPROVED,
            approved_by="human@example.com",
        )
    )
    db.flush()


def make_service(
    db: Session, responses: list[str | Exception], **config_overrides
) -> tuple[DesignAgentService, FakeLLMProvider]:
    fake = FakeLLMProvider(responses=responses)
    config = Settings(
        design_max_validation_retries=config_overrides.get("design_max_validation_retries", 2)
    )
    service = DesignAgentService(db, DesignAgent(fake), config=config, sleep=lambda _s: None)
    return service, fake


def test_successful_run_persists_design_and_execution_metadata(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    content = valid_design()
    content["source_story_id"] = "not-used-by-service"
    service, fake = make_service(db, [json.dumps(content)])

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert result.design_artefact.type == ArtefactType.DESIGN
    assert result.content["source_story_id"] == str(story.artefact_id)
    assert result.content["source_story_version"] == story.version
    assert "## 12. Acceptance-Test Scenarios" in result.markdown
    assert result.attempts == 1
    assert result.design_artefact.parent_ids == [str(story.artefact_id)]
    execution = workflow.agent_executions[0]
    assert execution.agent_type == "design"
    assert execution.status.value == "SUCCEEDED"
    assert execution.output_artefact_ids == [str(result.design_artefact.artefact_id)]
    assert fake.calls
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE


def test_unapproved_workflow_is_rejected_before_llm_call(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.AWAITING_PRODUCT_APPROVAL)
    story = make_story(db, workflow)
    service, fake = make_service(db, [json.dumps(valid_design())])

    with pytest.raises(DesignWorkflowError):
        service.run(workflow.workflow_id, story.artefact_id)

    assert fake.calls == []


def test_missing_criterion_coverage_exhausts_retry_and_persists_nothing(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    content = valid_design()
    content["test_scenarios"][0]["acceptance_criteria_ref"] = "Not in story"
    service, _ = make_service(
        db,
        [json.dumps(content)],
        design_max_validation_retries=0,
    )

    with pytest.raises(DesignGenerationFailedError) as error:
        service.run(workflow.workflow_id, story.artefact_id)

    assert error.value.validation_errors is not None
    assert not any(
        artefact.type == ArtefactType.DESIGN
        for artefact in ArtefactService(db).get_for_workflow(workflow.workflow_id)
    )
    assert workflow.current_state == WorkflowState.FAILED


def test_coverage_failure_retries_with_named_feedback_then_succeeds(db: Session) -> None:
    """End-to-end: an approved story goes through a first response that fails
    acceptance-criterion coverage, the bounded retry loop feeds back a
    correction naming the specific uncovered criterion (same pattern as the
    PM revision/retry path, see orchestrator/pm/service.py's
    _format_errors), a corrected second response passes, and exactly one
    versioned Design artefact is stored with the right parent, metadata,
    and a renderable Markdown document."""
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    failing_content = valid_design()
    failing_content["test_scenarios"][0]["acceptance_criteria_ref"] = "Not in story at all"
    passing_content = valid_design()
    passing_content["source_story_id"] = str(story.artefact_id)
    service, fake = make_service(
        db,
        [json.dumps(failing_content), json.dumps(passing_content)],
        design_max_validation_retries=1,
    )

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert result.attempts == 2
    assert len(fake.calls) == 2
    # The second call's messages include the retry-correction feedback,
    # naming the specific criterion that was uncovered (not just a count).
    second_call_text = " ".join(m.content for m in fake.calls[1])
    assert "The session moves to the selected date." in second_call_text
    assert "acceptance_coverage" in second_call_text

    assert result.design_artefact.type == ArtefactType.DESIGN
    assert result.design_artefact.version == 1
    assert result.design_artefact.parent_ids == [str(story.artefact_id)]
    assert result.design_artefact.content_hash is not None
    assert result.design_artefact.model_provider == "fake/fake/test-model"
    assert result.design_artefact.prompt_version
    all_design_artefacts = [
        a
        for a in ArtefactService(db).get_for_workflow(workflow.workflow_id)
        if a.type == ArtefactType.DESIGN
    ]
    assert len(all_design_artefacts) == 1
    assert "## 12. Acceptance-Test Scenarios" in result.markdown
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE

    audit_events = AuditService(db).list_for_artefact(result.design_artefact.artefact_id)
    assert any(e.event_type == AuditEventType.ARTEFACT_CREATED for e in audit_events)


def test_retry_replays_rejected_answer_before_feedback(db: Session) -> None:
    """Regression: without its own rejected answer, a model regenerated from
    scratch on every retry and made new mistakes each time."""
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    failing_content = valid_design()
    # Any validation failure will do. Not the design_id: the orchestrator now assigns that itself
    # (orchestrator/traceability/ids.py), so a bad one from the model is overwritten, not rejected.
    del failing_content["feature_overview"]
    failing_raw = json.dumps(failing_content)
    service, fake = make_service(
        db, [failing_raw, json.dumps(valid_design())], design_max_validation_retries=1
    )

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert result.attempts == 2
    first_call, second_call = fake.calls
    assert [m.role for m in first_call] == [LLMRole.SYSTEM, LLMRole.USER]
    assert [m.role for m in second_call] == [
        LLMRole.SYSTEM,
        LLMRole.USER,
        LLMRole.ASSISTANT,
        LLMRole.USER,
    ]
    assert second_call[2].content == failing_raw
    assert "feature_overview" in second_call[3].content


def test_missing_previously_optional_section_exhausts_retry_and_fails(db: Session) -> None:
    """A response missing a section (e.g. accessibility_requirements) that used to be
    optional-and-omittable must now trigger the same validation-retry path as any other
    missing section, and FAILED handling once retries are exhausted.
    """
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    content = valid_design()
    del content["accessibility_requirements"]
    service, fake = make_service(
        db,
        [json.dumps(content), json.dumps(content), json.dumps(content)],
        design_max_validation_retries=2,
    )

    with pytest.raises(DesignGenerationFailedError) as error:
        service.run(workflow.workflow_id, story.artefact_id)

    assert error.value.validation_errors is not None
    assert any(e.path == "accessibility_requirements" for e in error.value.validation_errors.errors)
    assert len(fake.calls) == 3
    assert not any(
        artefact.type == ArtefactType.DESIGN
        for artefact in ArtefactService(db).get_for_workflow(workflow.workflow_id)
    )
    assert workflow.current_state == WorkflowState.FAILED


def test_provider_failure_fails_execution_and_pauses_workflow(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    service, _ = make_service(db, [LLMProviderError("provider unavailable")] * 3)

    with pytest.raises(DesignGenerationFailedError) as raised:
        service.run(workflow.workflow_id, story.artefact_id)

    # A temporary provider failure pauses the run in DESIGN_RUNNING (resumable), never FAILED.
    assert raised.value.paused is True
    assert workflow.current_state == WorkflowState.DESIGN_RUNNING
    assert workflow.agent_executions[0].status.value == "FAILED"


# -- R1: the design's story reference is trusted-input-derived, never LLM-derived --------


def test_nonexistent_story_artefact_is_rejected_before_llm_call(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    service, fake = make_service(db, [json.dumps(valid_design())])

    with pytest.raises(DesignWorkflowError):
        service.run(workflow.workflow_id, uuid.uuid4())

    assert fake.calls == []


def test_story_artefact_of_wrong_type_is_rejected_before_llm_call(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    not_a_story = ArtefactService(db).create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"summary": "Some research"},
        produced_by="human",
    )
    service, fake = make_service(db, [json.dumps(valid_design())])

    with pytest.raises(DesignWorkflowError):
        service.run(workflow.workflow_id, not_a_story.artefact_id)

    assert fake.calls == []


def test_story_from_a_different_workflow_is_rejected_before_llm_call(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    other_workflow = make_workflow(db, WorkflowState.NEW)
    story_in_other_workflow = make_story(db, other_workflow)
    service, fake = make_service(db, [json.dumps(valid_design())])

    with pytest.raises(DesignWorkflowError):
        service.run(workflow.workflow_id, story_in_other_workflow.artefact_id)

    assert fake.calls == []


def test_llm_supplied_story_id_never_overrides_the_trusted_story_reference(db: Session) -> None:
    """The service must supply the story reference from the trusted input, never
    trust whatever source_story_id the LLM happens to return — even a
    completely wrong/foreign UUID from the model must not be stored."""
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    content = valid_design()
    content["source_story_id"] = str(uuid.uuid4())  # a wrong story id, from "the LLM"
    service, fake = make_service(db, [json.dumps(content)])

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert result.content["source_story_id"] == str(story.artefact_id)
    assert result.design_artefact.parent_ids == [str(story.artefact_id)]
    assert fake.calls


def test_correct_story_reference_passes_and_parent_ids_is_exactly_the_story(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    content = valid_design()
    content["source_story_id"] = str(story.artefact_id)
    service, fake = make_service(db, [json.dumps(content)])

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert result.design_artefact.parent_ids == [str(story.artefact_id)]
    assert result.content["source_story_id"] == str(story.artefact_id)
    assert fake.calls


# -- R4: malformed JSON from the LLM is retried, then fails cleanly ----------------------


def test_malformed_json_exhausts_retry_and_persists_nothing(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    service, fake = make_service(
        db,
        ["not valid json {{{", "still not valid json"],
        design_max_validation_retries=1,
    )

    with pytest.raises(DesignGenerationFailedError):
        service.run(workflow.workflow_id, story.artefact_id)

    assert len(fake.calls) == 2
    assert not any(
        artefact.type == ArtefactType.DESIGN
        for artefact in ArtefactService(db).get_for_workflow(workflow.workflow_id)
    )
    assert workflow.current_state == WorkflowState.FAILED


def test_malformed_json_then_valid_json_recovers_on_retry(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    content = valid_design()
    content["source_story_id"] = str(story.artefact_id)
    service, fake = make_service(
        db,
        ["not valid json {{{", json.dumps(content)],
        design_max_validation_retries=1,
    )

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert result.attempts == 2
    assert len(fake.calls) == 2
    assert result.design_artefact.type == ArtefactType.DESIGN


# -- R7: traceability queries, Design-specific, both directions --------------------------


def test_design_ancestors_and_descendants_are_queryable_both_directions(db: Session) -> None:
    """From a real, service-persisted Design artefact: walk ancestors
    (Design -> Story -> Opportunity -> Research) via get_parents, and from
    the Research artefact walk descendants back down to Design via
    get_children. Exercises the actual DesignAgentService.run() output,
    not a hand-built fixture, so the parent chain is the real one the
    service wires up."""
    workflow = make_workflow(db, WorkflowState.NEW)
    artefacts = ArtefactService(db)
    research = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.RESEARCH,
        content={"summary": "Users miss reading sessions."},
        produced_by="human",
    )
    opportunity = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.PRODUCT_OPPORTUNITY,
        content={"opportunity": "Let users reschedule."},
        produced_by="product_manager",
        parent_ids=[research.artefact_id],
    )
    story_content = dict(STORY)
    story_content["source_opportunity_ids"] = [str(opportunity.artefact_id)]
    story = artefacts.create(
        workflow_id=workflow.workflow_id,
        type=ArtefactType.USER_STORY,
        content=story_content,
        produced_by="product_manager",
        parent_ids=[opportunity.artefact_id],
    )
    workflow.current_state = WorkflowState.APPROVED_FOR_DESIGN
    db.flush()
    approve(workflow, db)
    design_content = valid_design()
    design_content["source_story_id"] = str(story.artefact_id)
    service, _ = make_service(db, [json.dumps(design_content)])

    result = service.run(workflow.workflow_id, story.artefact_id)
    design = result.design_artefact

    # Ancestors: Design -> Story -> Opportunity -> Research.
    design_parents = artefacts.get_parents(design.artefact_id)
    assert [p.id for p in design_parents] == [story.id]
    story_parents = artefacts.get_parents(story.artefact_id)
    assert [p.id for p in story_parents] == [opportunity.id]
    opportunity_parents = artefacts.get_parents(opportunity.artefact_id)
    assert [p.id for p in opportunity_parents] == [research.id]

    # Descendants: Research -> Opportunity -> Story -> Design.
    assert [c.id for c in artefacts.get_children(research.artefact_id)] == [opportunity.id]
    assert [c.id for c in artefacts.get_children(opportunity.artefact_id)] == [story.id]
    assert [c.id for c in artefacts.get_children(story.artefact_id)] == [design.id]


# -- R6: regeneration creates a new version, prior version stays queryable ---------------


def test_design_regeneration_creates_new_version_with_prior_version_intact(db: Session) -> None:
    """DesignAgentService.run() always creates a fresh lineage (there is no
    workflow transition today that re-enters DESIGN_RUNNING from
    DESIGN_COMPLETE — adding one is orchestration/state-machine wiring,
    out of scope for this task). The underlying versioning primitive
    (ArtefactService.create_version) that a future regeneration path would
    call is generic and already covered for artefacts in general
    (tests/test_artefact_service.py); this proves it specifically for
    Design content/schema shape: version 2 is created, version 1 remains
    unchanged and independently queryable, and get_history returns both."""
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    design_content = valid_design()
    design_content["source_story_id"] = str(story.artefact_id)
    service, _ = make_service(db, [json.dumps(design_content)])
    first_result = service.run(workflow.workflow_id, story.artefact_id)
    design_v1 = first_result.design_artefact

    artefacts = ArtefactService(db)
    regenerated_content = dict(design_v1.content)
    regenerated_content["feature_overview"] = "A revised feature overview after regeneration."
    design_v2 = artefacts.create_version(
        artefact_id=design_v1.artefact_id,
        content=regenerated_content,
        produced_by="design_agent",
        model_provider=design_v1.model_provider,
        prompt_version=design_v1.prompt_version,
    )

    assert design_v2.version == 2
    assert design_v2.artefact_id == design_v1.artefact_id
    assert design_v2.content["feature_overview"] == "A revised feature overview after regeneration."

    reloaded_v1 = artefacts.get_version(design_v1.artefact_id, 1)
    assert reloaded_v1.content["feature_overview"] == design_v1.content["feature_overview"]
    assert reloaded_v1.id == design_v1.id

    history = artefacts.get_history(design_v1.artefact_id)
    assert [a.version for a in history] == [1, 2]

    latest = artefacts.get_latest_version(design_v1.artefact_id)
    assert latest.id == design_v2.id
    # Regeneration inherits the same parent (the story), never overwriting it.
    assert design_v2.parent_ids == design_v1.parent_ids == [str(story.artefact_id)]


def test_cost_reported_by_the_provider_is_recorded_on_the_execution(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    service, fake = make_service(db, [json.dumps(valid_design())])
    fake.estimated_cost_usd = 0.00123

    service.run(workflow.workflow_id, story.artefact_id)

    assert float(workflow.agent_executions[0].estimated_cost) == pytest.approx(0.00123)


def test_no_cost_is_recorded_when_the_provider_reports_none(db: Session) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    service, _ = make_service(db, [json.dumps(valid_design())])

    service.run(workflow.workflow_id, story.artefact_id)

    assert workflow.agent_executions[0].estimated_cost is None
