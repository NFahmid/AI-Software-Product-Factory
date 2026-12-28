"""Fixtures for the FR-19 failure-path tests.

Faults are injected with plain test doubles at the LLM client (``FakeLLMProvider`` scripted with
exceptions or text) and, for the engineering stage, with the existing test-only injector in
``tests/engineering/fault_injection.py``. No real LLM, GitLab or Docker is used.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Generator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gtaf_factory.agents.design.agent import DesignAgent
from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.api.main import app
from gtaf_factory.api.routes.workflows import get_design_agent_service, get_pm_agent_service
from gtaf_factory.database.models import Artefact, AuditEvent, Workflow
from gtaf_factory.database.session import engine, get_db
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.pm.service import PMAgentService
from tests.fakes.llm_provider import FakeLLMProvider

HUMAN = {"X-Actor-Id": "Test Human"}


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
def fake_llm() -> FakeLLMProvider:
    return FakeLLMProvider(responses=[])


@pytest.fixture()
def sleeps() -> list[float]:
    """Every backoff a service asked for; tests never really wait."""
    return []


@pytest.fixture()
def client(
    db: Session, fake_llm: FakeLLMProvider, sleeps: list[float]
) -> Generator[TestClient, None, None]:
    def override_db() -> Generator[Session, None, None]:
        yield db

    def override_pm() -> PMAgentService:
        return PMAgentService(db, PMAgent(fake_llm), sleep=sleeps.append)

    def override_design() -> DesignAgentService:
        return DesignAgentService(db, DesignAgent(fake_llm), sleep=sleeps.append)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_pm_agent_service] = override_pm
    app.dependency_overrides[get_design_agent_service] = override_design
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        for dep in (get_db, get_pm_agent_service, get_design_agent_service):
            app.dependency_overrides.pop(dep, None)


def new_workflow(client: TestClient) -> str:
    response = client.post(
        "/workflows",
        json={
            "title": "Missed Reading Schedule",
            "description": "Users lose progress when they miss scheduled reading sessions.",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["workflow_id"]


def count(db: Session, model: Any) -> int:
    return db.scalar(select(func.count()).select_from(model)) or 0


def artefacts_of(db: Session, workflow_id: str) -> list[Artefact]:
    return list(
        db.scalars(
            select(Artefact)
            .where(Artefact.workflow_id == uuid.UUID(workflow_id))
            .order_by(Artefact.created_at, Artefact.version)
        )
    )


def audit_of(db: Session, workflow_id: str) -> list[AuditEvent]:
    return list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workflow_id == uuid.UUID(workflow_id))
            .order_by(AuditEvent.sequence)
        )
    )


def state_of(db: Session, workflow_id: str) -> str:
    workflow = db.get(Workflow, uuid.UUID(workflow_id))
    assert workflow is not None
    db.refresh(workflow)
    return str(workflow.current_state)


Snapshot = Callable[[], dict[str, Any]]
