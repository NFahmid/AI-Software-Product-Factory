"""review audit event types

Adds the ``audit_event_type`` enum values the Reviewer Agent records (FR-16): REVIEW_STARTED and
REVIEW_FAILED. A finished review uses the existing REVIEW_COMPLETED.

Revision ID: c4a8e2f1d7b6
Revises: b7d41e9c3a08
Create Date: 2026-10-08 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4a8e2f1d7b6"
down_revision: str | Sequence[str] | None = "b7d41e9c3a08"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPE_VALUES = ("REVIEW_STARTED", "REVIEW_FAILED")


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as d1eb422a98ae).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added enum values: PostgreSQL has no ``ALTER TYPE ... DROP VALUE``, and
    rows may already reference them by the time a downgrade runs (same accepted limitation as
    d1eb422a98ae's downgrade).
    """
