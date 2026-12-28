"""Fixtures for the recovery tests.

* ``recovery_db_url`` / ``rdb``: a throw-away database with real commits, for the hard-kill tests
  (a hard kill is only believable against a database that really commits). Created per test
  session, migrated to head, dropped at the end; the development database is never written to.
* ``db`` / ``client`` / ``fake_llm`` / ``sleeps``: the rolled-back transaction and the API client
  of the failure-path tests, for the stage tests that simulate a kill by rolling back everything
  the stage had not committed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from gtaf_factory.database.config import settings
from tests.failure_paths.conftest import client, db, fake_llm, sleeps  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def recovery_db_url() -> Generator[URL, None, None]:
    base = make_url(settings.database_url)
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    name = f"gtaf_recovery_{uuid.uuid4().hex[:10]}"
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError as exc:
        admin.dispose()
        pytest.skip(f"PostgreSQL is not reachable ({type(exc.orig).__name__})")
    url = base.set(database=name)
    env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if done.returncode != 0:
        pytest.fail(f"alembic upgrade failed:\n{done.stdout}\n{done.stderr}")
    try:
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture()
def rdb(recovery_db_url: URL) -> Generator[Session, None, None]:
    """A session on the throw-away database; whatever a test commits stays (until the end)."""
    engine = create_engine(recovery_db_url)
    session = Session(engine, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
