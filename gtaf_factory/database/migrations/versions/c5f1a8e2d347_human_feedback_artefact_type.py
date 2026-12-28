"""human feedback artefact type

``artefact_type``: HUMAN_FEEDBACK, what a person found after the factory delivered a change
(``factory feedback``).

Revision ID: c5f1a8e2d347
Revises: b2e8d4f6a913
Create Date: 2026-11-06 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5f1a8e2d347"
down_revision: str | Sequence[str] | None = "b2e8d4f6a913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside Alembic's transaction on Postgres.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE artefact_type ADD VALUE IF NOT EXISTS 'HUMAN_FEEDBACK'")


def downgrade() -> None:
    """Downgrade schema.

    Nothing to undo: PostgreSQL has no ``ALTER TYPE ... DROP VALUE`` (same accepted limitation as
    f3b7a91c2e45).
    """
