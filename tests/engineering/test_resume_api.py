"""``POST /workflows/{id}/resume`` for a failed engineering step: restored when the failure allows
an automatic resume, refused (409) when it needs a human, and unchanged for everything else."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.agents.engineer.models import CodingStatus, FailureCategory
from gtaf_factory.api.main import app
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import get_db
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from tests.engineering.failure_support import audit_events, harness_failure, inject, run, state_of
from tests.engineering.run_support import RunEnv, make_run_env


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db)


@pytest.fixture()
def client(db: Session) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


def fail_with_config_problem(env: RunEnv) -> None:
    injector, _ = inject(env)
    injector.fail(
        "sandbox.baseline",
        SandboxError(SandboxFailureCategory.IMAGE_NOT_FOUND, "the sandbox image is missing"),
    )
    assert run(env).status == "FAILED"


def test_a_failed_engineering_step_is_restored_to_its_last_valid_state(
    env: RunEnv, client: TestClient
) -> None:
    fail_with_config_problem(env)
    assert state_of(env) is WorkflowState.FAILED

    response = client.post(f"/workflows/{env.workflow_id}/resume")

    assert response.status_code == 200, response.text
    assert response.json()["current_state"] == WorkflowState.READY_FOR_IMPLEMENTATION.value
    assert state_of(env) is WorkflowState.READY_FOR_IMPLEMENTATION
    resumed = [e for e in audit_events(env) if e.event_type is AuditEventType.WORKFLOW_RESUMED]
    assert len(resumed) == 1  # one event, even though two layers take part
    # it can now be run again; the retry cap and the escalation rules still apply there
    assert run(env).status == "SUCCEEDED"


def test_a_failure_that_needs_a_human_is_refused_with_409(env: RunEnv, client: TestClient) -> None:
    injector, _ = inject(env)
    injector.always(
        "harness",
        harness_failure("unchanged", FailureCategory.NO_CHANGES, status=CodingStatus.NO_CHANGES),
    )
    run(env)

    response = client.post(f"/workflows/{env.workflow_id}/resume")

    assert response.status_code == 409
    assert "override" in response.json()["detail"]
    assert state_of(env) is WorkflowState.FAILED


def test_a_failed_workflow_that_never_ran_engineering_is_still_terminal(
    db: Session, client: TestClient
) -> None:
    workflow = Workflow(name="failed in PM", created_by="human")
    db.add(workflow)
    db.flush()
    workflow.current_state = WorkflowState.FAILED
    db.flush()

    response = client.post(f"/workflows/{workflow.workflow_id}/resume")

    assert response.status_code == 409
    assert "terminal state" in response.json()["detail"]
