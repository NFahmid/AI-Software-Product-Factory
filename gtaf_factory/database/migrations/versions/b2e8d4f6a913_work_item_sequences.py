"""work item sequences

Project-scoped counters for orchestrator-assigned story and design ids (``US-007``, ``DS-007``).
Before this, the model wrote the id and copied the prompt's example, so every workflow on a project
was ``US-001`` (``gtaf_factory.orchestrator.traceability.ids``).

Revision ID: b2e8d4f6a913
Revises: a7f3c2d91e48
Create Date: 2026-11-05 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b2e8d4f6a913"
down_revision: str | Sequence[str] | None = "a7f3c2d91e48"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "work_item_sequences",
        sa.Column("project_key", sa.String(length=512), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("last_value", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "updated_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("project_key", "kind"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("work_item_sequences")
