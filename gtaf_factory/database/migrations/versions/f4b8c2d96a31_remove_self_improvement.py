"""remove self-improvement tables

Drops ``factory_lessons``, ``mr_outcomes`` and ``improvement_archive``, added by d7a3c5e1f948,
together with their rows. That earlier revision stays in the chain so that databases already on it
can upgrade.

The ``LIVE_EVALUATION`` value stays in the ``artefact_type`` enum: PostgreSQL has no
``ALTER TYPE ... DROP VALUE``. Nothing reads or writes it any more.

Revision ID: f4b8c2d96a31
Revises: d7a3c5e1f948
Create Date: 2026-11-27 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f4b8c2d96a31"
down_revision: str | Sequence[str] | None = "d7a3c5e1f948"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _now() -> sa.TextClause:
    return sa.text("now()")


def upgrade() -> None:
    """Upgrade schema."""
    # Dropping a table also drops its indexes.
    op.drop_table("improvement_archive")
    op.drop_table("mr_outcomes")
    op.drop_table("factory_lessons")


def downgrade() -> None:
    """Downgrade schema: recreate the tables, empty."""
    op.create_table(
        "factory_lessons",
        sa.Column("lesson_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository", sa.String(length=600), nullable=False),
        sa.Column("agent", sa.String(length=32), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", postgresql.TIMESTAMP(timezone=True), server_default=_now(), nullable=False
        ),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("decided_by", sa.String(length=200), nullable=True),
        sa.PrimaryKeyConstraint("lesson_id"),
    )
    op.create_index("ix_factory_lessons_repository", "factory_lessons", ["repository"])
    op.create_index("ix_factory_lessons_fingerprint", "factory_lessons", ["fingerprint"])

    op.create_table(
        "mr_outcomes",
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository", sa.String(length=600), nullable=False),
        sa.Column("mr_iid", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(length=24), nullable=False),
        sa.Column("human_commits", sa.Integer(), nullable=False),
        sa.Column("human_lines_changed", sa.Integer(), nullable=False),
        sa.Column(
            "checked_at", postgresql.TIMESTAMP(timezone=True), server_default=_now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("workflow_id"),
    )
    op.create_index("ix_mr_outcomes_repository", "mr_outcomes", ["repository"])

    op.create_table(
        "improvement_archive",
        sa.Column("round_id", sa.String(length=32), nullable=False),
        sa.Column("pattern_key", sa.String(length=200), nullable=False),
        sa.Column("pattern", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("plan_text", sa.Text(), nullable=False),
        sa.Column("candidates", postgresql.JSONB(), nullable=False),
        sa.Column("branch", sa.String(length=200), nullable=True),
        sa.Column("mr_url", sa.String(length=1000), nullable=True),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.Column(
            "created_at", postgresql.TIMESTAMP(timezone=True), server_default=_now(), nullable=False
        ),
        sa.Column(
            "updated_at", postgresql.TIMESTAMP(timezone=True), server_default=_now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("round_id"),
    )
    op.create_index("ix_improvement_archive_pattern_key", "improvement_archive", ["pattern_key"])
