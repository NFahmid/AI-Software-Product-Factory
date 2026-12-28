"""The escalation migration applies and reverts cleanly on a fresh database.

The test creates its own throw-away database on the server the tests already use (it connects to
the server's ``postgres`` maintenance database to do so), runs Alembic against *that* database
only (``DATABASE_URL`` is overridden for the subprocess), and drops it afterwards. No other
database is migrated.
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

from gtaf_factory.database.config import settings

ROOT = Path(__file__).resolve().parents[2]
DAY4_REVISION = "f3b7a91c2e45"
DAY4_ENUM_VALUES = {
    "workflow_state": {"HUMAN_INTERVENTION_REQUIRED"},
    "artefact_type": {"ESCALATION_REPORT"},
    "approval_type": {"INTERVENTION_RESOLUTION"},
    "audit_event_type": {
        "LOOP_LIMIT_REACHED",
        "ESCALATION_ENTERED",
        "INTERVENTION_RESOLVED",
        "ITERATIONS_GRANTED",
    },
}


@pytest.fixture()
def fresh_database() -> Generator[URL, None, None]:
    base = make_url(settings.database_url)
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    name = f"gtaf_migtest_{uuid.uuid4().hex[:10]}"
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError as exc:
        admin.dispose()
        pytest.skip(f"PostgreSQL is not reachable ({type(exc.orig).__name__})")
    try:
        yield base.set(database=name)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def alembic(url: URL, *args: str) -> None:
    env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    done = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, f"alembic {' '.join(args)} failed:\n{done.stdout}\n{done.stderr}"


def enum_values(url: URL, type_name: str) -> set[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                    "WHERE t.typname = :name"
                ),
                {"name": type_name},
            )
            return {r[0] for r in rows}
    finally:
        engine.dispose()


def has_column(url: URL, table: str, column: str) -> bool:
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return (
                conn.execute(
                    text(
                        "SELECT 1 FROM information_schema.columns "
                        "WHERE table_name = :t AND column_name = :c"
                    ),
                    {"t": table, "c": column},
                ).first()
                is not None
            )
    finally:
        engine.dispose()


def test_upgrade_downgrade_and_upgrade_again_on_a_fresh_database(fresh_database: URL) -> None:
    alembic(fresh_database, "upgrade", "head")
    for type_name, values in DAY4_ENUM_VALUES.items():
        assert values <= enum_values(fresh_database, type_name), type_name
    assert has_column(fresh_database, "workflows", "granted_iterations")

    # one step back: the column goes. (PostgreSQL cannot drop an enum value, so the added values
    # stay in the types; the downgrade says so and nothing refers to them any more.)
    alembic(fresh_database, "downgrade", "e91b3c5a7d20")
    assert not has_column(fresh_database, "workflows", "granted_iterations")

    alembic(fresh_database, "upgrade", "head")
    assert has_column(fresh_database, "workflows", "granted_iterations")
    for type_name, values in DAY4_ENUM_VALUES.items():
        assert values <= enum_values(fresh_database, type_name), type_name


def test_the_day_4_revision_is_the_head_and_follows_day_2() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    # Later migrations (repo profile, repo connections) build on it: one head, escalation in its chain.
    heads = script.get_heads()
    assert len(heads) == 1
    assert DAY4_REVISION in {r.revision for r in script.walk_revisions("base", heads[0])}
    assert script.get_revision(DAY4_REVISION).down_revision == "e91b3c5a7d20"
