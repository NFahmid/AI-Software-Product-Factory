"""SQLAlchemy engine/session setup.

Per docs/architecture.md §1.3 and §1.9: this module is the only place that
owns the database engine/session lifecycle. FastAPI request handlers and
the orchestrator depend on `get_db` / `SessionLocal`, never construct their
own engine.
"""

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from gtaf_factory.database.config import settings

engine = create_engine(settings.database_url, pool_pre_ping=True, future=True)

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    """Shared declarative base for all ORM models (see database/models/)."""


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency yielding a per-request session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ClickUp sync (off unless configured): runs after a commit that changes a workflow, never inside it.
from gtaf_factory.integrations.clickup.hooks import install_if_enabled  # noqa: E402

install_if_enabled(SessionLocal)

# Post-workflow evaluation (off unless SELF_IMPROVE_ENABLED): queues a job after a finishing commit.
from gtaf_factory.database.self_improve_hook import (  # noqa: E402
    install_if_enabled as install_self_improve_hook,
)

install_self_improve_hook(SessionLocal)
