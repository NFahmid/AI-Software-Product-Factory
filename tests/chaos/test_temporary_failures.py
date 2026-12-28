"""Chaos: a temporary failure at any outside call never moves a workflow to FAILED.

Every stage meets GitLab, git, the model provider or the network. A blip there (a dropped
connection, a timeout, a rate limit, a provider 5xx, an empty answer) is injected at each stage
and never cleared. The property checked for every case is the same:

* no ``STATE_TRANSITIONED -> FAILED`` event was written (the workflow was never failed);
* the workflow stays in the stage it was in (paused or simply left to run again), and
* once the fault clears, running the same stage again finishes it, with nothing before it redone.

A last case shows the guard is not vacuous: a failure a retry cannot cure (a rejected API key)
*does* fail the workflow. Fakes only: the model, the diff source and the GitLab client.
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
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.gitlab.errors import (
    GitLabTimeoutError,
    NetworkError,
    RateLimitedError,
)
from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMEmptyResponseError,
    LLMRateLimitError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.orchestrator.audit import AuditService
from gtaf_factory.orchestrator.design.exceptions import DesignGenerationFailedError
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.review import (
    DiffFailureReason,
    DiffUnavailableError,
    ReviewOutcome,
    ReviewStepService,
)
from gtaf_factory.orchestrator.transient import DEFAULT_STAGE_RETRY, paused_stage
from tests.failure_paths.conftest import new_workflow, state_of
from tests.fakes.diff_source import FakeDiffSource
from tests.fakes.llm_provider import FakeLLMProvider
from tests.merge_request.support import MockGitLab, make_service, review_world
from tests.review.support import ReviewWorld, dumps, findings
from tests.test_design_agent import valid_design
from tests.test_design_agent_service import approve, make_story, make_workflow
from tests.test_pm_run_endpoint import valid_pm_response

#: More faults than any retry plan allows: the fault never clears on its own.
NEVER_CLEARS = 20

LLM_FAULTS = [
    pytest.param(lambda: LLMServerError("HTTP 503"), id="provider-5xx"),
    pytest.param(lambda: LLMConnectionError("connection reset"), id="connection-reset"),
    pytest.param(lambda: LLMTimeoutError("timed out"), id="timeout"),
    pytest.param(lambda: LLMRateLimitError("429"), id="rate-limit"),
    pytest.param(lambda: LLMEmptyResponseError("empty completion"), id="empty-answer"),
]
GITLAB_FAULTS = [
    pytest.param(lambda: NetworkError("git clone failed (exit 128): early EOF"), id="network"),
    pytest.param(lambda: GitLabTimeoutError("timed out after 300s"), id="timeout"),
    pytest.param(lambda: RateLimitedError("429"), id="rate-limit"),
]


def never_failed(db: Session, workflow_id: uuid.UUID | str) -> None:
    """The workflow was never moved to FAILED (the property of the whole suite)."""
    events = AuditService(db).list_for_workflow(uuid.UUID(str(workflow_id)))
    failed = [
        e
        for e in events
        if e.event_type is AuditEventType.STATE_TRANSITIONED
        and str((e.event_metadata or {}).get("to_state", "")).rsplit(".", 1)[-1] == "FAILED"
    ]
    assert failed == [], [e.event_metadata for e in failed]


# ----- PM (through the API) ----------------------------------------------------------------------


@pytest.mark.parametrize("fault", LLM_FAULTS)
def test_pm_never_fails_on_a_temporary_provider_fault(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, fault: Any
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [fault() for _ in range(NEVER_CLEARS)]

    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code >= 400

    never_failed(db, workflow_id)
    assert state_of(db, workflow_id) == "PM_RUNNING"
    assert paused_stage(db, uuid.UUID(workflow_id)) is not None
    fake_llm.responses = [valid_pm_response()]
    response = client.post(f"/workflows/{workflow_id}/run-pm")
    assert response.status_code == 200, response.text
    assert state_of(db, workflow_id) == "AWAITING_PRODUCT_APPROVAL"


# ----- Design (through its service) --------------------------------------------------------------


@pytest.mark.parametrize("fault", LLM_FAULTS)
def test_design_never_fails_on_a_temporary_provider_fault(db: Session, fault: Any) -> None:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    fake = FakeLLMProvider(responses=[fault() for _ in range(NEVER_CLEARS)])
    service = DesignAgentService(
        db,
        DesignAgent(fake),
        config=Settings(design_max_validation_retries=2),
        sleep=lambda _: None,
    )

    with pytest.raises(DesignGenerationFailedError) as raised:
        service.run(workflow.workflow_id, story.artefact_id)

    assert raised.value.paused is True
    never_failed(db, workflow.workflow_id)
    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.DESIGN_RUNNING
    fake.responses = [json.dumps(valid_design())]
    service.run(workflow.workflow_id, story.artefact_id)
    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.DESIGN_COMPLETE


# ----- Review: the diff download and the Reviewer's provider -------------------------------------


def test_review_never_fails_when_the_diff_cannot_be_downloaded(db: Session) -> None:
    world = ReviewWorld(db)
    lost = [
        DiffUnavailableError(DiffFailureReason.TRANSIENT, "early EOF", retryable=True)
        for _ in range(DEFAULT_STAGE_RETRY.max_attempts)
    ]
    service, _, _ = world.service(
        [dumps(findings("passed"))], diff_source=FakeDiffSource(failures=lost)
    )
    step = ReviewStepService(db, service, sleep=lambda _: None)

    assert step.run(world.workflow_id).outcome is ReviewOutcome.STALLED

    never_failed(db, world.workflow_id)
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING
    assert step.run(world.workflow_id).outcome is ReviewOutcome.PASSED


@pytest.mark.parametrize("fault", LLM_FAULTS[:4])
def test_review_never_fails_on_a_temporary_reviewer_provider_fault(db: Session, fault: Any) -> None:
    world = ReviewWorld(db)
    service, _, _ = world.service(
        [fault() for _ in range(NEVER_CLEARS)], diff_source=FakeDiffSource()
    )
    step = ReviewStepService(db, service, sleep=lambda _: None)

    assert step.run(world.workflow_id).outcome is ReviewOutcome.STALLED

    never_failed(db, world.workflow_id)
    db.refresh(world.workflow)
    assert world.workflow.current_state is WorkflowState.REVIEW_RUNNING


# ----- Draft merge request ------------------------------------------------------------------------


@pytest.mark.parametrize("fault", GITLAB_FAULTS)
def test_the_draft_mr_never_fails_the_workflow_on_a_temporary_gitlab_fault(
    db: Session, fault: Any
) -> None:
    world = review_world(db)
    gitlab = MockGitLab()
    gitlab.fail["create"] = [fault()]
    service, _ = make_service(db, gitlab)

    failed = service.run(world.workflow_id)

    assert failed.retryable and failed.to_state is WorkflowState.REVIEW_PASSED
    never_failed(db, world.workflow_id)
    assert service.run(world.workflow_id).to_state is WorkflowState.AWAITING_HUMAN_REVIEW


# ----- the guard is not vacuous -------------------------------------------------------------------


def test_a_fault_a_retry_cannot_cure_still_fails_the_workflow(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMAuthenticationError("401 rejected key")]

    client.post(f"/workflows/{workflow_id}/run-pm")

    assert state_of(db, workflow_id) == "FAILED"
    with pytest.raises(AssertionError):
        never_failed(db, workflow_id)
