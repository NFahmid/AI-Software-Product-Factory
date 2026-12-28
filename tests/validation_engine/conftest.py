"""Fixtures for the persistence tests: the real PostgreSQL database, one rolled-back transaction
per test (the same approach as tests/test_artefact_service.py).

If no database answers, the persistence tests skip with the reason instead of erroring, so the
engine's own tests still run on a machine without Postgres (``docker compose up -d postgres``
and ``alembic upgrade head`` bring it up).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Generator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from gtaf_factory.database.config import settings
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import Artefact, ArtefactStatus, ArtefactType
from gtaf_factory.database.session import engine
from gtaf_factory.orchestrator.artefacts import ArtefactService


@pytest.fixture(scope="session")
def database_problem() -> str | None:
    """Why there is no database (checked once per session, with a short timeout), or None."""
    probe = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    try:
        with probe.connect():
            return None
    except OperationalError as exc:
        return f"PostgreSQL is not reachable ({type(exc.orig).__name__})"
    finally:
        probe.dispose()


@pytest.fixture()
def db(database_problem: str | None) -> Generator[Session, None, None]:
    if database_problem:
        pytest.skip(database_problem)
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
def workflow(db: Session) -> Workflow:
    workflow = Workflow(name="CI result tests", created_by="tests@example.com")
    db.add(workflow)
    db.flush()
    return workflow


@pytest.fixture()
def make_engineering_run(db: Session, workflow: Workflow) -> Callable[..., Artefact]:
    """Create an ENGINEERING_RUN artefact (a new lineage) for ``workflow``."""

    def _make(iteration: int = 1, *, other_workflow: Workflow | None = None) -> Artefact:
        return ArtefactService(db).create(
            (other_workflow or workflow).workflow_id,
            ArtefactType.ENGINEERING_RUN,
            {
                "schema": "engineering-run/2",
                "run_id": f"eng-{uuid.uuid4().hex[:6]}",
                "iteration": iteration,
            },
            produced_by="engineering_run",
            status=ArtefactStatus.DRAFT,
        )

    return _make


@pytest.fixture()
def engineering_run_iteration(db: Session, workflow: Workflow):
    """Create an ENGINEERING_RUN for a given iteration (a new lineage per call)."""

    def _make(iteration: int, repository: str = "bookreader/bookreader-web") -> Artefact:
        return ArtefactService(db).create(
            workflow.workflow_id,
            ArtefactType.ENGINEERING_RUN,
            {
                "schema": "engineering-run/2",
                "run_id": f"eng-{uuid.uuid4().hex[:6]}",
                "iteration": iteration,
                "repository": {"name": repository},
            },
            produced_by="engineering_run",
            status=ArtefactStatus.DRAFT,
        )

    return _make


@pytest.fixture()
def engineering_run(make_engineering_run: Callable[..., Artefact]) -> Artefact:
    return make_engineering_run()
