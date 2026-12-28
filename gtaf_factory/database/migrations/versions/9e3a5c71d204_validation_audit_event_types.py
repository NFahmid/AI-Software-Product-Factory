"""validation audit event types

Adds the ``audit_event_type`` enum values the validation engine records (FR-16):
VALIDATION_STARTED, VALIDATION_CHECK_COMPLETED and VALIDATION_COMPLETED. A failed validation
is recorded with the existing FAILURE type. The ``CI_RESULT`` artefact type already exists.

Revision ID: 9e3a5c71d204
Revises: 7c9b2f41a6d3
Create Date: 2026-10-06 00:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9e3a5c71d204"
down_revision: str | Sequence[str] | None = "7c9b2f41a6d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPE_VALUES = (
    "VALIDATION_STARTED",
    "VALIDATION_CHECK_COMPLETED",
    "VALIDATION_COMPLETED",
)


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as d1eb422a98ae).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added enum values: PostgreSQL has no ``ALTER TYPE ... DROP VALUE``,
    and rows may already reference them by the time a downgrade runs — the same accepted
    limitation as d1eb422a98ae's downgrade.
    """
