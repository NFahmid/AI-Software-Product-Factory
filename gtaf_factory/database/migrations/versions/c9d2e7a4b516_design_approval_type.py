"""design approval type

The optional design gate (a person approves, rejects or sends back the Design Agent's output before
implementation starts) records its decisions as ``Approval`` rows of their own type:

* ``approval_type``: DESIGN_APPROVAL.

No new workflow state or audit event type: the gate reuses DESIGN_COMPLETE, DESIGN_RUNNING and
CANCELLED, and the existing HUMAN_APPROVAL / HUMAN_REJECTION / HUMAN_REVISION_REQUESTED events.

Revision ID: c9d2e7a4b516
Revises: b8e4f1a2c703
Create Date: 2026-10-14 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c9d2e7a4b516"
down_revision: str | Sequence[str] | None = "b8e4f1a2c703"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps migrations in
    # on Postgres, so autocommit it (same pattern as f3b7a91c2e45).
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE approval_type ADD VALUE IF NOT EXISTS 'DESIGN_APPROVAL'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added enum value: PostgreSQL has no ``ALTER TYPE ... DROP VALUE``, and rows
    may already reference it (same accepted limitation as f3b7a91c2e45's downgrade).
    """
