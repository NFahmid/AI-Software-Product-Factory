"""A database that went away mid-run must be reported as that, not as a bare exception name."""

from __future__ import annotations

from sqlalchemy.exc import OperationalError, PendingRollbackError

from gtaf_factory.cli.errors import classify


def test_a_connection_lost_in_the_middle_of_a_run_says_what_happened_and_what_to_do() -> None:
    headline, category, hint = classify(PendingRollbackError("rolled back due to a flush error"))

    assert "connection was lost" in headline and category == "UNKNOWN"
    assert hint is not None and "docker start gtaf-postgres" in hint
    assert "answer that it is dead" in hint


def test_a_database_that_is_down_at_the_start_is_still_reported_as_not_reachable() -> None:
    headline, _, hint = classify(OperationalError("SELECT 1", {}, Exception("refused")))

    assert headline == "The database is not reachable." and hint is not None
