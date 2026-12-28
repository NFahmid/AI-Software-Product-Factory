"""merge request note ids are 64-bit

GitLab's note ids have passed the 32-bit limit, so storing a real review comment failed.

Revision ID: a3c8e5f1b207
Revises: f7d2b9e4a613
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3c8e5f1b207"
down_revision: str | Sequence[str] | None = "f7d2b9e4a613"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("mr_sync_state", "last_seen_note_id"),
    ("mr_feedback_threads", "first_note_id"),
    ("mr_feedback_threads", "last_human_note_id"),
)


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.alter_column(table, column, existing_type=sa.Integer(), type_=sa.BigInteger())


def downgrade() -> None:
    """Fails if a stored id no longer fits, rather than cutting it."""
    for table, column in _COLUMNS:
        op.alter_column(table, column, existing_type=sa.BigInteger(), type_=sa.Integer())
