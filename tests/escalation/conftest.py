"""The escalation tests use the same real-PostgreSQL, one-rolled-back-transaction-per-test
fixture as the review-loop tests (they skip, with the reason, when no database is reachable).

``client`` hands every request the test's own savepoint-bound session (as
tests/test_workflow_api.py does), so the API and the assertions see the same rows.
"""

from __future__ import annotations

from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.api.main import app
from gtaf_factory.database.session import get_db
from tests.review_loop.conftest import database_problem, db

__all__ = ["client", "database_problem", "db"]


@pytest.fixture()
def client(db: Session) -> Generator[TestClient, None, None]:
    def override_get_db() -> Generator[Session, None, None]:
        yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
