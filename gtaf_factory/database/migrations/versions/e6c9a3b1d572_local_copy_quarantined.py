"""local copy quarantined

A local copy whose running app left something the factory will not touch (a link pointing out of
the folder, a device file) is marked ``QUARANTINED``: host git operations on it are refused until
the person deletes it (``gtaf_factory.orchestrator.local_copies.app_session``).

Revision ID: e6c9a3b1d572
Revises: d4a7c1e9b236
Create Date: 2026-10-19 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e6c9a3b1d572"
down_revision: str | Sequence[str] | None = "d4a7c1e9b236"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE local_copy_status ADD VALUE IF NOT EXISTS 'QUARANTINED'")


def downgrade() -> None:
    """Downgrade schema.

    PostgreSQL cannot drop a value from an enum; the value stays (it is unused once no row has it).
    """
    op.execute("UPDATE local_copies SET status = 'ACTIVE' WHERE status = 'QUARANTINED'")
