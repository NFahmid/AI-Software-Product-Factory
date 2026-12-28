"""A FAILED workflow resumes at the stage that failed: review, PM or Design.

A review that could not download its diff used to leave only one way on: a new engineering run,
though the commit was pushed and CI had passed. ``gtaf_factory.orchestrator.stage_resume`` returns
the workflow to the stage that failed, audited, within a resume budget.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.agents.design import DesignAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.integrations.llm.exceptions import LLMAuthenticationError
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.design.exceptions import DesignGenerationFailedError
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.review import (
    DiffFailureReason,
    DiffUnavailableError,
    ReviewOutcome,
    ReviewStepService,
)
from gtaf_factory.orchestrator.stage_resume import (
    StageResumeRefusedError,
    check_stage_resume,
    prepare_stage_resume,
)
from gtaf_factory.orchestrator.state_machine import WorkflowStateMachine
from gtaf_factory.orchestrator.state_machine.exceptions import InvalidWorkflowTransitionError
from tests.failure_paths.conftest import new_workflow, state_of
from tests.fakes.diff_source import FakeDiffSource
from tests.fakes.llm_provider import FakeLLMProvider
from tests.review.support import ReviewWorld, dumps, findings
from tests.test_design_agent import valid_design
from tests.test_design_agent_service import approve, make_story, make_workflow
from tests.test_pm_run_endpoint import valid_pm_response

BY = "Test Human"


def failed_review(db: Session, reason: DiffFailureReason) -> tuple[ReviewWorld, Any]:
    """A workflow whose review FAILED on a diff error that is not retried."""
    world = ReviewWorld(db)
    error = DiffUnavailableError(reason, "git clone failed (exit 128)", retryable=False)
    service, fake, _ = world.service(
        [dumps(findings("passed"))], diff_source=FakeDiffSource(failures=[error])
    )
    result = ReviewStepService(db, service, sleep=lambda _s: None).run(world.workflow_id)
    assert result.outcome is ReviewOutcome.FAILED
    return world, service


def test_a_failed_review_resumes_at_the_review_and_passes(db: Session) -> None:
    world, service = failed_review(db, DiffFailureReason.PERMISSION_DENIED)

    plan = check_stage_resume(db, world.workflow_id)
    assert (plan.stage, plan.target_state) == ("review", WorkflowState.REVIEW_RUNNING)
    assert plan.category == "DIFF_UNAVAILABLE" and plan.earlier_resumes == 0
    prepare_stage_resume(db, world.workflow_id, by=BY)
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING

    # The access was fixed: the same review step runs again, for the same commit.
    result = ReviewStepService(db, service, sleep=lambda _s: None).run(world.workflow_id)

    assert result.outcome is ReviewOutcome.PASSED
    resumed = [
        e
        for e in AuditService(db).list_for_workflow(world.workflow_id)
        if e.event_type is AuditEventType.WORKFLOW_RESUMED
    ]
    assert len(resumed) == 1
    meta = resumed[0].event_metadata
    assert (meta["step"], meta["resume"], meta["restored_state"]) == (
        "review",
        "stage",
        "REVIEW_RUNNING",
    )
    assert resumed[0].actor_id == BY


def test_a_branch_that_moved_after_ci_is_not_resumed(db: Session) -> None:
    world, _ = failed_review(db, DiffFailureReason.HEAD_MISMATCH)

    with pytest.raises(StageResumeRefusedError) as refused:
        check_stage_resume(db, world.workflow_id)

    assert refused.value.code == "not_resumable" and "moved" in str(refused.value)


def test_the_resume_budget_is_enforced(db: Session) -> None:
    class OneResume:
        class _Retry:
            max_resumes = 1

        def engineering_retry(self) -> Any:
            return self._Retry()

    world, _ = failed_review(db, DiffFailureReason.PERMISSION_DENIED)
    prepare_stage_resume(db, world.workflow_id, by=BY, policy=OneResume())
    # it fails again the same way
    machine = WorkflowStateMachine()
    machine.transition(db, world.workflow, WorkflowState.FAILED)

    with pytest.raises(StageResumeRefusedError) as refused:
        check_stage_resume(db, world.workflow_id, policy=OneResume())

    assert refused.value.code == "too_many"


def test_a_workflow_that_did_not_fail_is_not_resumed(db: Session) -> None:
    world = ReviewWorld(db)

    with pytest.raises(StageResumeRefusedError) as refused:
        check_stage_resume(db, world.workflow_id)

    assert refused.value.code == "not_failed"


def test_the_state_machine_only_restores_to_a_stage_state(db: Session) -> None:
    world, _ = failed_review(db, DiffFailureReason.PERMISSION_DENIED)

    with pytest.raises(InvalidWorkflowTransitionError):
        WorkflowStateMachine().restore_for_stage_resume(
            db, world.workflow, WorkflowState.REVIEW_PASSED
        )


def test_a_failed_pm_run_resumes_at_pm(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = ["{ not json"] * 10  # every answer invalid: PM fails for good
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 422
    assert state_of(db, workflow_id) == "FAILED"

    plan = prepare_stage_resume(db, uuid.UUID(workflow_id), by=BY)
    db.commit()
    assert plan.stage == "pm" and state_of(db, workflow_id) == "PM_RUNNING"

    fake_llm.responses = [valid_pm_response()]
    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200, response.text
    assert response.json()["current_state"] == "AWAITING_PRODUCT_APPROVAL"


def test_a_failed_design_run_resumes_at_design(db: Session) -> None:
    workflow: Workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    fake = FakeLLMProvider(responses=[LLMAuthenticationError("401")])
    service = DesignAgentService(
        db,
        DesignAgent(fake),
        config=Settings(design_max_validation_retries=2),
        sleep=lambda _s: None,
    )
    with pytest.raises(DesignGenerationFailedError):
        service.run(workflow.workflow_id, story.artefact_id)
    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.FAILED  # a rejected key is not temporary

    plan = prepare_stage_resume(db, workflow.workflow_id, by=BY)
    assert plan.stage == "design"
    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.DESIGN_RUNNING

    fake.responses = [json.dumps(valid_design())]  # the key was fixed
    service.run(workflow.workflow_id, story.artefact_id)

    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.DESIGN_COMPLETE
