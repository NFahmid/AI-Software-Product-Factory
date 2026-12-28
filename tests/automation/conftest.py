"""Fixtures for the full-automation tests. Throwaway database only (``DATABASE_URL``)."""

from __future__ import annotations

import io
import uuid
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console
from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.automation.authority import AutomationAuthority
from gtaf_factory.automation.decider import AutomationDecider
from gtaf_factory.automation.limits import defaults
from gtaf_factory.database.models.automation import AutomationTask, AutomationTaskState
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from gtaf_factory.database.session import engine
from gtaf_factory.policy_engine import PolicyEngine

PERSON = "Dana Reviewer"
RUNNER = "test-runner"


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


@pytest.fixture(scope="session")
def policy() -> PolicyEngine:
    return PolicyEngine.from_directory()


def make_repo(db: Session, *, enabled: bool = True, backlog: str | None = "901") -> RepoConnection:
    conn = RepoConnection(
        label=f"repo-{uuid.uuid4().hex[:6]}",
        gitlab_url="https://gitlab.example.com",
        project_path=f"group/project-{uuid.uuid4().hex[:6]}",
        base_branch="main",
        bot_name="factory-bot",
        bot_email="bot@example.com",
        allowed=True,
        created_by=PERSON,
        automation_enabled=enabled,
    )
    db.add(conn)
    db.flush()
    if backlog:
        switch.link_backlog(
            db, connection_id=conn.connection_id, list_id=backlog, name="Backlog", url=None
        )
    return conn


def make_workflow(
    db: Session, state: WorkflowState, conn: RepoConnection | None = None, **extra: Any
) -> Workflow:
    workflow = Workflow(
        name="automation test",
        created_by="automation",
        current_state=state,
        repo_connection_id=conn.connection_id if conn else None,
        **extra,
    )
    db.add(workflow)
    db.flush()
    return workflow


def attach_task(db: Session, workflow: Workflow, session_id: uuid.UUID) -> AutomationTask:
    task = AutomationTask(
        clickup_task_id=f"cu{uuid.uuid4().hex[:8]}",
        title="a task",
        workflow_id=workflow.workflow_id,
        repo_connection_id=workflow.repo_connection_id,
        session_id=session_id,
        state=AutomationTaskState.RUNNING.value,
    )
    db.add(task)
    db.flush()
    return task


@pytest.fixture()
def automation_on(db: Session) -> Any:
    conn = make_repo(db)
    session = switch.enable(db, actor=PERSON)
    return SimpleNamespace(conn=conn, session=session)


def make_ctx(db: Session, policy: PolicyEngine) -> Any:
    @contextmanager
    def session() -> Iterator[Session]:
        yield db

    buffer = io.StringIO()
    return SimpleNamespace(
        session=session,
        policy_factory=lambda: policy,
        console=Console(file=buffer, width=200),
        output=buffer,
        design_approval=False,
    )


def make_decider(session_id: uuid.UUID, **kw: Any) -> AutomationDecider:
    authority = AutomationAuthority(session_id=session_id, on_behalf_of=PERSON, runner_id=RUNNER)
    return AutomationDecider(authority=authority, limits=kw.pop("limits", defaults()), **kw)
