"""One process drives a workflow at a time.

A person at the menu and the full-automation service work on the same database; without a lease
both could resume the same workflow and start two engineering runs on it. ``drive_lease`` takes a
PostgreSQL session-level advisory lock named after the workflow for as long as one process drives
it. The lock lives on its own autocommit connection, so it never holds a transaction open, and
PostgreSQL drops it by itself when that process dies (nothing to clean up after a crash).

It fails open: on a database that has no advisory locks, or when the lock cannot be asked for at
all, the workflow is driven as before (the state machine still refuses invalid moves).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger("gtaf.drive_lease")

SessionFactory = Callable[[], AbstractContextManager[Session]]


def lease_key(workflow_id: uuid.UUID | str) -> str:
    return f"gtaf:drive:{workflow_id}"


def _try_lock(conn: Connection, key: str) -> bool:
    return bool(
        conn.execute(text("SELECT pg_try_advisory_lock(hashtext(:k))"), {"k": key}).scalar()
    )


def _unlock(conn: Connection, key: str) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(hashtext(:k))"), {"k": key})


@contextmanager
def drive_lease(session_factory: SessionFactory, workflow_id: uuid.UUID) -> Iterator[bool]:
    """Yield True while this process holds the workflow's lease, False when another one does."""
    key = lease_key(workflow_id)
    with session_factory() as db:
        bind: Any = db.get_bind()
        if getattr(getattr(bind, "dialect", None), "name", "") != "postgresql":
            yield True
            return
        own: Connection | None = None
        try:
            if isinstance(bind, Engine):
                own = bind.connect().execution_options(isolation_level="AUTOCOMMIT")
                conn = own
            else:  # a session bound to one connection (tests): lock on that connection
                conn = bind
            held = _try_lock(conn, key)
        except Exception:  # noqa: BLE001 - fail open: the lease is a guard, not a requirement
            logger.warning("drive lease for %s could not be taken; driving without it", key)
            if own is not None:
                own.close()
            yield True
            return
        try:
            yield held
        finally:
            if held:
                try:
                    _unlock(conn, key)
                except Exception:  # noqa: BLE001 - closing the connection drops it anyway
                    logger.warning("drive lease for %s could not be released cleanly", key)
            if own is not None:
                own.close()


def lease_is_held(session_factory: SessionFactory, workflow_id: uuid.UUID) -> bool:
    """Whether some process drives the workflow now (a read: takes and gives the lock back)."""
    with drive_lease(session_factory, workflow_id) as held:
        return not held


__all__ = ["drive_lease", "lease_is_held", "lease_key"]
