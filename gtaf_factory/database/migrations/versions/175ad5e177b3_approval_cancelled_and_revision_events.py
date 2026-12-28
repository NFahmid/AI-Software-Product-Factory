"""approval cancelled and revision audit event types

Adds the schema changes for the product approval gate:

- New ``approval_decision`` enum value: CANCELLED (the ``Approval`` row
  now also represents a human's cancellation decision at the product
  approval gate, reusing the existing model rather than adding a
  second one — ``REVISION_REQUESTED`` already existed in the initial schema but
  was unused by any code before this).
- New ``audit_event_type`` enum values: HUMAN_REVISION_REQUESTED,
  WORKFLOW_CANCELLED.

Revision ID: 175ad5e177b3
Revises: 3264178f6496
Create Date: 2026-09-24 00:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '175ad5e177b3'
down_revision: str | Sequence[str] | None = '3264178f6496'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_APPROVAL_DECISION_VALUES = ("CANCELLED",)

NEW_AUDIT_EVENT_TYPE_VALUES = (
    "HUMAN_REVISION_REQUESTED",
    "WORKFLOW_CANCELLED",
)


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block
    # Alembic wraps migrations in by default on Postgres, so autocommit
    # each ADD VALUE individually (same pattern as d1eb422a98ae).
    with op.get_context().autocommit_block():
        for value in NEW_APPROVAL_DECISION_VALUES:
            op.execute(f"ALTER TYPE approval_decision ADD VALUE IF NOT EXISTS '{value}'")
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added enum values: PostgreSQL has no
    ``ALTER TYPE ... DROP VALUE``, and rows may already reference them
    by the time a downgrade runs — same accepted limitation as
    d1eb422a98ae's downgrade.
    """
