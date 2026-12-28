"""The merge request tests use the real-PostgreSQL, one-rolled-back-transaction-per-test fixture
of the review tests (they skip, with the reason, when no database is reachable). GitLab is always
a mock: nothing here reaches a real repository."""

from tests.review_loop.conftest import database_problem, db

__all__ = ["database_problem", "db"]
