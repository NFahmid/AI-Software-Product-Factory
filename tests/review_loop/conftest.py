"""Fixtures for the review-loop tests: the real PostgreSQL database, one rolled-back transaction
per test (as in tests/review/conftest.py); without a database the tests skip with the reason."""

from __future__ import annotations

from collections.abc import Generator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from gtaf_factory.database.config import settings
from gtaf_factory.database.session import engine


@pytest.fixture(scope="session")
def database_problem() -> str | None:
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
