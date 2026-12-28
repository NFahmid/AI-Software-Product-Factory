"""ci gate audit event type

Adds the ``audit_event_type`` enum value CI_GATE_EVALUATED: the CI gate's decision for one
iteration (outcome, blocking checks, warnings, CI result artefact id). A guarded transition that
the gate refuses is recorded with the existing FAILURE type.

Revision ID: b7d41e9c3a08
Revises: 9e3a5c71d204
Create Date: 2026-10-07 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7d41e9c3a08"
down_revision: str | Sequence[str] | None = "9e3a5c71d204"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPE_VALUES = ("CI_GATE_EVALUATED",)


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as d1eb422a98ae).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added enum value: PostgreSQL has no ``ALTER TYPE ... DROP VALUE``, and
    rows may already reference it by the time a downgrade runs (same accepted limitation as
    d1eb422a98ae's downgrade).
    """
