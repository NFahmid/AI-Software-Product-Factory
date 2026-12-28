"""check list verification

A generated CI check list is run once in the sandbox, on a fresh checkout, before any agent works
with it (stack compatibility plan, Phase 0):

* ``validation_config_drafts.verification`` (JSONB, nullable): the outcome of that run (each
  check, whether the environment or the repository was at fault), or NULL while it has not run;
* ``audit_event_type``: VALIDATION_CONFIG_VERIFIED.

Revision ID: b8e4d2f61a37
Revises: c5f1a8e2d347
Create Date: 2026-11-15 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b8e4d2f61a37"
down_revision: str | Sequence[str] | None = "c5f1a8e2d347"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "validation_config_drafts",
        sa.Column("verification", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS 'VALIDATION_CONFIG_VERIFIED'"
        )


def downgrade() -> None:
    """Drops the column; the enum value stays (PostgreSQL cannot drop one)."""
    op.drop_column("validation_config_drafts", "verification")
