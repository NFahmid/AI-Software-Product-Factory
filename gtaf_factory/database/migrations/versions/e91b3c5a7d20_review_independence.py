"""review independence

Adds what the Reviewer's independence record (RQ4) needs to be stored:

* the ``audit_event_type`` value REVIEW_INDEPENDENCE_VIOLATION: a review refused because the
  Reviewer would be the same model as the Engineering run (policy ``require_different``);
* ``agent_executions.run_metadata`` (JSONB, nullable): structured facts about one execution that
  have no column of their own. Existing rows are untouched (NULL).

Revision ID: e91b3c5a7d20
Revises: c4a8e2f1d7b6
Create Date: 2026-10-09 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e91b3c5a7d20"
down_revision: str | Sequence[str] | None = "c4a8e2f1d7b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPE_VALUES = ("REVIEW_INDEPENDENCE_VIOLATION",)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "agent_executions",
        sa.Column("run_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as d1eb422a98ae).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Drops the column. Does not remove the added enum value: PostgreSQL has no
    ``ALTER TYPE ... DROP VALUE``, and rows may already reference it by the time a downgrade
    runs (same accepted limitation as d1eb422a98ae's downgrade).
    """
    op.drop_column("agent_executions", "run_metadata")
