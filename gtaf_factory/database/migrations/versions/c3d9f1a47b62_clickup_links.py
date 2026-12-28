"""clickup links

The ClickUp integration keeps one list per repository and one task per workflow in a single
ClickUp folder. ``clickup_links`` remembers which ClickUp id belongs to which repository or
workflow, so the integration only ever writes to ids it created itself.

Revision ID: c3d9f1a47b62
Revises: b8e4d2f61a37
Create Date: 2026-11-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c3d9f1a47b62"
down_revision: str | Sequence[str] | None = "b8e4d2f61a37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "clickup_links",
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("key", sa.String(length=600), nullable=False),
        sa.Column("clickup_id", sa.String(length=64), nullable=False),
        sa.Column("parent_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("url", sa.String(length=512), nullable=True),
        sa.Column("content_hash", sa.String(length=64), nullable=True),
        sa.Column("last_synced_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("kind", "key"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("clickup_links")
