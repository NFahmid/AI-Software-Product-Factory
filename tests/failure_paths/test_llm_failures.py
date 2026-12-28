"""FR-19 categories 2-5 at the LLM boundary: schema failure, LLM failure, rate limit, timeout.

The faults are scripted exceptions and
texts of ``FakeLLMProvider`` (no real model is called, nothing really sleeps). Checked for the PM
Agent through the HTTP API and for the Design Agent through its service.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.design import DesignAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models import AgentExecution, AuditEvent
from gtaf_factory.database.models.agent_execution import AgentExecutionStatus
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMEmptyResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestRejectedError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.orchestrator.design.exceptions import DesignGenerationFailedError
from gtaf_factory.orchestrator.design.service import DesignAgentService
from tests.failure_paths.conftest import artefacts_of, audit_of, new_workflow, state_of
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_design_agent import valid_design
from tests.test_design_agent_service import approve, make_story, make_workflow
from tests.test_pm_run_endpoint import VALID_OPPORTUNITY, VALID_STORY, valid_pm_response

# policies/retry_policy.yaml: LLM_API_ERROR 3 attempts, RATE_LIMITED 5 (2 s x2, max 60 s,
# honours Retry-After), TIMEOUT 2. Delays carry equal jitter: between half and all of the ceiling.
LLM_API_ERROR_ATTEMPTS, RATE_LIMITED_ATTEMPTS, TIMEOUT_ATTEMPTS = 3, 5, 2
# The PM Agent's own generate-validate loop (database/config.py): the first answer and its
# corrections.
PM_ATTEMPTS = Settings().pm_max_validation_retries + 1


def execution_of(db: Session, workflow_id: str) -> AgentExecution:
    return db.scalars(
        select(AgentExecution).where(AgentExecution.workflow_id == uuid.UUID(workflow_id))
    ).one()


def events(db: Session, workflow_id: str, kind: AuditEventType) -> list[AuditEvent]:
    return [e for e in audit_of(db, workflow_id) if e.event_type is kind]


def agent_failures(db: Session, workflow_id: str) -> list[AuditEvent]:
    """The agent execution's own FAILURE event (a pause adds a separate ``stage_paused`` one)."""
    return [
        e
        for e in events(db, workflow_id, AuditEventType.FAILURE)
        if (e.event_metadata or {}).get("event") != "stage_paused"
    ]


def pauses(db: Session, workflow_id: str) -> list[AuditEvent]:
    return [
        e
        for e in events(db, workflow_id, AuditEventType.FAILURE)
        if (e.event_metadata or {}).get("event") == "stage_paused"
    ]


def only_the_problem_statement(db: Session, workflow_id: str) -> None:
    kinds = [str(a.type) for a in artefacts_of(db, workflow_id)]
    assert kinds == ["RESEARCH"], f"a failed run left {kinds}"


def assert_failed_run(
    client: TestClient,
    db: Session,
    response: Any,
    workflow_id: str,
    *,
    status: int,
    category: str,
    attempts: int,
    retries: int,
    exhausted: bool | None = None,
    paused: bool = False,
) -> None:
    """A run that ended on a provider failure. A temporary cause (``paused``) leaves the workflow
    in PM_RUNNING, resumable (``gtaf_factory.orchestrator.transient``); one a retry cannot cure
    moves it to FAILED."""
    expected_state = "PM_RUNNING" if paused else "FAILED"
    # the API response
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert error["category"] == category
    assert error["workflow_id"] == workflow_id and error["state"] == expected_state
    # state and preservation: the problem statement intact, no partial artefact
    assert state_of(db, workflow_id) == expected_state
    only_the_problem_statement(db, workflow_id)
    # the execution and its tokens: failed attempts are counted, not dropped
    execution = execution_of(db, workflow_id)
    assert execution.status is AgentExecutionStatus.FAILED
    assert execution.retry_count == retries
    assert execution.error_message and execution.error_message.startswith(category)
    # the audit trail: a categorised FAILURE event and one RETRY event per retry
    (failure,) = agent_failures(db, workflow_id)
    meta = failure.event_metadata
    assert (meta["category"], meta["attempts"], meta["agent"]) == (
        category,
        attempts,
        "product_manager",
    )
    assert meta["stage"] == "pm_run" and meta["last_valid_state"] == "NEW"
    if exhausted is not None:
        assert meta["retries_exhausted"] is exhausted
    assert len(events(db, workflow_id, AuditEventType.RETRY)) == retries
    # a pause is recorded as such, with the stage and the category; a failure records none
    found = pauses(db, workflow_id)
    if paused:
        (pause,) = found
        assert pause.event_metadata["stage"] == "pm"
        assert pause.event_metadata["category"] == category
        assert pause.event_metadata["resumable"] is True
    else:
        assert found == []


# ----- category 3: LLM failure ----------------------------------------------------------------


@pytest.mark.parametrize(
    "fault",
    [
        LLMServerError("OpenRouter server error (HTTP 503)."),
        LLMConnectionError("OpenRouter request failed: connection reset"),
        LLMEmptyResponseError("OpenRouter returned an empty completion."),
    ],
    ids=["5xx", "connection", "empty"],
)
def test_a_transient_llm_failure_is_retried_and_the_run_then_succeeds(
    client: TestClient,
    db: Session,
    fake_llm: FakeLLMProvider,
    sleeps: list[float],
    fault: LLMProviderError,
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [fault, valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert (
        response.status_code == 200
        and response.json()["current_state"] == "AWAITING_PRODUCT_APPROVAL"
    )
    assert len(fake_llm.calls) == 2
    (retry,) = events(db, workflow_id, AuditEventType.RETRY)
    assert retry.event_metadata["details"]["category"] == "LLM_API_ERROR"
    assert retry.event_metadata["attempt"] == 1
    assert len(sleeps) == 1 and 0.5 <= sleeps[0] <= 1.0  # 1 s base, equal jitter
    assert execution_of(db, workflow_id).retry_count == 1


@pytest.mark.parametrize(
    "fault",
    [
        LLMServerError("OpenRouter server error (HTTP 500)."),
        LLMConnectionError("OpenRouter request failed: name resolution"),
        LLMEmptyResponseError("OpenRouter returned an empty completion."),
    ],
    ids=["5xx", "connection", "empty"],
)
def test_an_llm_failure_that_does_not_clear_pauses_after_the_bound(
    client: TestClient,
    db: Session,
    fake_llm: FakeLLMProvider,
    sleeps: list[float],
    fault: LLMProviderError,
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [fault] * 10

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert_failed_run(
        client, db, response, workflow_id, status=502, category="LLM_API_ERROR",
        attempts=LLM_API_ERROR_ATTEMPTS, retries=LLM_API_ERROR_ATTEMPTS - 1, exhausted=True,
        paused=True,
    )  # fmt: skip
    assert len(fake_llm.calls) == LLM_API_ERROR_ATTEMPTS  # bounded: 3 calls, not 10
    assert len(sleeps) == LLM_API_ERROR_ATTEMPTS - 1
    assert sleeps[1] > sleeps[0] * 0.9 or sleeps[1] >= 1.0  # the backoff grows


@pytest.mark.parametrize(
    "fault",
    [LLMAuthenticationError("OpenRouter rejected the configured API key (HTTP 401)."),
     LLMRequestRejectedError("OpenRouter request rejected (HTTP 400): bad request")],
    ids=["rejected key", "rejected request"],
)  # fmt: skip
def test_a_failure_a_retry_cannot_cure_is_not_retried(
    client: TestClient,
    db: Session,
    fake_llm: FakeLLMProvider,
    sleeps: list[float],
    fault: LLMProviderError,
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [fault, valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert_failed_run(
        client, db, response, workflow_id, status=502, category="LLM_API_ERROR",
        attempts=1, retries=0, exhausted=False,
    )  # fmt: skip
    assert len(fake_llm.calls) == 1 and sleeps == []


# ----- category 4: rate limit -------------------------------------------------------------------


def test_a_rate_limit_without_retry_after_backs_off_and_recovers(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, sleeps: list[float]
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMRateLimitError("429"), LLMRateLimitError("429"), valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200
    assert len(sleeps) == 2
    assert 1.0 <= sleeps[0] <= 2.0 and 2.0 <= sleeps[1] <= 4.0  # 2 s, then 4 s, equal jitter
    categories = [
        e.event_metadata["details"]["category"]
        for e in events(db, workflow_id, AuditEventType.RETRY)
    ]
    assert categories == ["RATE_LIMITED", "RATE_LIMITED"]


def test_a_rate_limit_with_retry_after_waits_exactly_that_long(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, sleeps: list[float]
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMRateLimitError("429", retry_after=7.0), valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200
    assert sleeps == [7.0]
    (retry,) = events(db, workflow_id, AuditEventType.RETRY)
    assert retry.event_metadata["details"]["retry_after_seconds"] == 7.0


def test_a_retry_after_longer_than_the_policy_will_wait_pauses_the_run_at_once(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, sleeps: list[float]
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMRateLimitError("429", retry_after=600.0), valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert_failed_run(
        client, db, response, workflow_id, status=429, category="RATE_LIMITED",
        attempts=1, retries=0, paused=True,
    )  # fmt: skip
    assert len(fake_llm.calls) == 1 and sleeps == []


def test_a_rate_limit_that_never_clears_pauses_after_five_attempts(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, sleeps: list[float]
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMRateLimitError("429")] * 20

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert_failed_run(
        client, db, response, workflow_id, status=429, category="RATE_LIMITED",
        attempts=RATE_LIMITED_ATTEMPTS, retries=RATE_LIMITED_ATTEMPTS - 1, exhausted=True,
        paused=True,
    )  # fmt: skip
    assert len(fake_llm.calls) == RATE_LIMITED_ATTEMPTS and len(sleeps) == 4


# ----- category 5: timeout (LLM call) ---------------------------------------------------------


def test_an_llm_timeout_is_retried_once_then_pauses(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, sleeps: list[float]
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMTimeoutError("timed out")] * 5

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert_failed_run(
        client, db, response, workflow_id, status=504, category="TIMEOUT",
        attempts=TIMEOUT_ATTEMPTS, retries=TIMEOUT_ATTEMPTS - 1, exhausted=True,
        paused=True,
    )  # fmt: skip
    assert len(fake_llm.calls) == TIMEOUT_ATTEMPTS


def test_a_paused_pm_run_goes_on_when_it_runs_again(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    """The pause keeps the workflow in PM_RUNNING; running the stage again (the CLI's Retry now /
    Resume) finishes it as a first run, not a revision."""
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMServerError("503")] * LLM_API_ERROR_ATTEMPTS
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 502
    assert state_of(db, workflow_id) == "PM_RUNNING"

    fake_llm.responses = [valid_pm_response()]
    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200, response.text
    assert response.json()["current_state"] == "AWAITING_PRODUCT_APPROVAL"
    kinds = [str(a.type) for a in artefacts_of(db, workflow_id)]
    assert kinds.count("USER_STORY") == 1


def test_an_llm_timeout_that_clears_on_the_retry_succeeds(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [LLMTimeoutError("timed out"), valid_pm_response()]

    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200


# ----- category 2: schema failure ---------------------------------------------------------------


def story_with(**changes: Any) -> str:
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": {**VALID_STORY, **changes}})


def opportunity_with(**changes: Any) -> str:
    return json.dumps({"opportunity": {**VALID_OPPORTUNITY, **changes}, "user_story": VALID_STORY})


BAD_PM_OUTPUTS = {
    "malformed json": "{ this is not json",
    "not an object": json.dumps(["opportunity", "user_story"]),
    "missing top-level key": json.dumps({"opportunity": VALID_OPPORTUNITY}),
    "story missing a field": story_with(acceptance_criteria=None),
    "story wrong type": story_with(acceptance_criteria="one long string, not a list"),
    "story bad enum": story_with(priority="urgent!!"),
    "opportunity bad enum": opportunity_with(priority="critical"),
    "opportunity wrong type": opportunity_with(target_users="everyone"),
    "story with unknown field": story_with(severity="s1"),
}


@pytest.mark.parametrize("name", sorted(BAD_PM_OUTPUTS))
def test_invalid_pm_output_is_corrected_then_fails_with_nothing_stored_as_valid(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider, sleeps: list[float], name: str
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [BAD_PM_OUTPUTS[name]] * (PM_ATTEMPTS + 1)

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 422, response.text
    assert response.json()["error"]["category"] == "SCHEMA_VALIDATION"
    assert response.json()["error"]["state"] == "FAILED"
    assert len(fake_llm.calls) == PM_ATTEMPTS  # the first answer and its corrections: bounded
    assert sleeps == []  # a bad answer is corrected at once, not waited for
    assert state_of(db, workflow_id) == "FAILED"
    only_the_problem_statement(db, workflow_id)  # nothing from the failed run is left as valid
    execution = execution_of(db, workflow_id)
    assert execution.status is AgentExecutionStatus.FAILED
    assert execution.retry_count == PM_ATTEMPTS - 1
    assert execution.error_message
    assert execution.input_tokens == PM_ATTEMPTS * 42  # all attempts
    assert execution.output_tokens == PM_ATTEMPTS * 17
    (failure,) = agent_failures(db, workflow_id)
    assert failure.event_metadata["category"] == "SCHEMA_VALIDATION"
    assert failure.event_metadata["attempts"] == PM_ATTEMPTS
    assert len(events(db, workflow_id, AuditEventType.RETRY)) == PM_ATTEMPTS - 1


def test_the_model_can_correct_itself_after_a_schema_failure(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    fake_llm.responses = [story_with(priority="urgent!!"), valid_pm_response()]

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 200 and response.json()["attempts"] == 2
    assert "priority" in json.dumps(fake_llm.calls[1][-1].content)  # the errors were fed back
    execution = execution_of(db, workflow_id)
    assert execution.status is AgentExecutionStatus.SUCCEEDED
    assert execution.input_tokens == 2 * 42  # both calls are counted
    assert len(events(db, workflow_id, AuditEventType.RETRY)) == 1
    assert [str(a.type) for a in artefacts_of(db, workflow_id)].count("USER_STORY") == 1


def test_a_failed_revision_leaves_the_approved_versions_untouched(
    client: TestClient, db: Session, fake_llm: FakeLLMProvider
) -> None:
    from tests.failure_paths.conftest import HUMAN

    workflow_id = new_workflow(client)
    fake_llm.responses = [valid_pm_response()]
    client.post(f"/workflows/{workflow_id}/run-pm")
    client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "make it smaller"},
        headers=HUMAN,
    )
    before = {(str(a.type), a.version, a.content_hash) for a in artefacts_of(db, workflow_id)}
    fake_llm.responses = [story_with(priority="urgent!!")] * PM_ATTEMPTS

    response = client.post(f"/workflows/{workflow_id}/run-pm")

    assert response.status_code == 422
    after = {(str(a.type), a.version, a.content_hash) for a in artefacts_of(db, workflow_id)}
    assert after == before  # no new version of the opportunity, none of the story
    assert state_of(db, workflow_id) == "FAILED"


# ----- the Design Agent: same behaviour through its service ---------------------------


@pytest.fixture()
def design(db: Session) -> Any:
    workflow = make_workflow(db, WorkflowState.APPROVED_FOR_DESIGN)
    approve(workflow, db)
    story = make_story(db, workflow)
    fake = FakeLLMProvider(responses=[])
    sleeps: list[float] = []
    service = DesignAgentService(
        db,
        DesignAgent(fake),
        config=Settings(design_max_validation_retries=2),
        sleep=sleeps.append,
    )
    return workflow, story, fake, sleeps, service


def design_failure_checks(
    db: Session, workflow: Any, category: str, attempts: int, *, paused: bool = False
) -> None:
    db.refresh(workflow)
    expected = WorkflowState.DESIGN_RUNNING if paused else WorkflowState.FAILED
    assert workflow.current_state is expected
    kinds = sorted(str(a.type) for a in artefacts_of(db, str(workflow.workflow_id)))
    assert kinds == ["USER_STORY"]  # the approved story is intact, no design was stored
    (execution,) = workflow.agent_executions
    assert execution.status is AgentExecutionStatus.FAILED
    (failure,) = agent_failures(db, str(workflow.workflow_id))
    meta = failure.event_metadata
    assert (meta["category"], meta["attempts"], meta["agent"]) == (category, attempts, "design")
    assert meta["stage"] == "design_run" and meta["last_valid_state"] == "APPROVED_FOR_DESIGN"
    found = pauses(db, str(workflow.workflow_id))
    if paused:
        (pause,) = found
        assert pause.event_metadata["stage"] == "design"
    else:
        assert found == []


@pytest.mark.parametrize(
    ("fault", "category", "attempts"),
    [
        (LLMServerError("503"), "LLM_API_ERROR", LLM_API_ERROR_ATTEMPTS),
        (LLMConnectionError("reset"), "LLM_API_ERROR", LLM_API_ERROR_ATTEMPTS),
        (LLMRateLimitError("429"), "RATE_LIMITED", RATE_LIMITED_ATTEMPTS),
        (LLMTimeoutError("slow"), "TIMEOUT", TIMEOUT_ATTEMPTS),
    ],
    ids=["5xx", "connection", "rate limit", "timeout"],
)
def test_design_retries_a_transient_failure_up_to_the_bound_then_pauses(
    db: Session, design: Any, fault: LLMProviderError, category: str, attempts: int
) -> None:
    workflow, story, fake, sleeps, service = design
    fake.responses = [fault] * 20

    with pytest.raises(DesignGenerationFailedError) as raised:
        service.run(workflow.workflow_id, story.artefact_id)

    assert raised.value.category == category and raised.value.paused is True
    assert len(fake.calls) == attempts and len(sleeps) == attempts - 1
    design_failure_checks(db, workflow, category, attempts, paused=True)


def test_a_paused_design_goes_on_when_it_runs_again(db: Session, design: Any) -> None:
    workflow, story, fake, _sleeps, service = design
    fake.responses = [LLMServerError("503")] * LLM_API_ERROR_ATTEMPTS
    with pytest.raises(DesignGenerationFailedError):
        service.run(workflow.workflow_id, story.artefact_id)
    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.DESIGN_RUNNING

    fake.responses = [json.dumps(valid_design())]
    result = service.run(workflow.workflow_id, story.artefact_id)

    db.refresh(workflow)
    assert workflow.current_state is WorkflowState.DESIGN_COMPLETE
    assert result.design_artefact is not None


def test_design_honours_retry_after_and_recovers(db: Session, design: Any) -> None:
    workflow, story, fake, sleeps, service = design
    fake.responses = [LLMRateLimitError("429", retry_after=9.0), json.dumps(valid_design())]

    result = service.run(workflow.workflow_id, story.artefact_id)

    assert sleeps == [9.0] and result.attempts == 1
    (execution,) = workflow.agent_executions
    assert execution.retry_count == 1 and execution.status is AgentExecutionStatus.SUCCEEDED


def test_design_does_not_retry_a_rejected_key(db: Session, design: Any) -> None:
    workflow, story, fake, sleeps, service = design
    fake.responses = [LLMAuthenticationError("401"), json.dumps(valid_design())]

    with pytest.raises(DesignGenerationFailedError) as raised:
        service.run(workflow.workflow_id, story.artefact_id)

    assert raised.value.paused is False
    assert len(fake.calls) == 1 and sleeps == []
    design_failure_checks(db, workflow, "LLM_API_ERROR", 1)


DESIGN_BAD = {
    "malformed json": "not json at all",
    "missing section": json.dumps({k: v for k, v in valid_design().items() if k != "components"}),
    "wrong type": json.dumps({**valid_design(), "edge_cases": "none"}),
}


@pytest.mark.parametrize("name", sorted(DESIGN_BAD))
def test_invalid_design_output_is_corrected_then_fails_with_no_design_stored(
    db: Session, design: Any, name: str
) -> None:
    workflow, story, fake, sleeps, service = design
    fake.responses = [DESIGN_BAD[name]] * 6

    with pytest.raises(DesignGenerationFailedError) as raised:
        service.run(workflow.workflow_id, story.artefact_id)

    assert raised.value.category == "SCHEMA_VALIDATION"
    assert len(fake.calls) == 3 and sleeps == []
    design_failure_checks(db, workflow, "SCHEMA_VALIDATION", 3)
    (execution,) = workflow.agent_executions
    assert execution.input_tokens == 3 * 42  # the failed attempts are counted
