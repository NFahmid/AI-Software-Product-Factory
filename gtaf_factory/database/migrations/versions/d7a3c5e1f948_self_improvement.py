"""self-improvement: live evaluation artefact type, lessons, MR outcomes, improvement archive

``artefact_type``: LIVE_EVALUATION, the grade a jury gave a delivered change after running it.
New tables: ``factory_lessons`` (notes for agents, approved by a person), ``mr_outcomes`` (what
finally happened to each merge request) and ``improvement_archive`` (every improvement tried, with
its scores).

Revision ID: d7a3c5e1f948
Revises: c3d9f1a47b62
Create Date: 2026-11-23 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d7a3c5e1f948"
down_revision: str | Sequence[str] | None = "c3d9f1a47b62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _now() -> sa.TextClause:
    return sa.text("now()")


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside Alembic's transaction on Postgres.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE artefact_type ADD VALUE IF NOT EXISTS 'LIVE_EVALUATION'")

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


def downgrade() -> None:
    """Downgrade schema.

    The ``LIVE_EVALUATION`` enum value stays: PostgreSQL has no ``ALTER TYPE ... DROP VALUE`` (same
    accepted limitation as f3b7a91c2e45).
    """
    op.drop_index("ix_improvement_archive_pattern_key", table_name="improvement_archive")
    op.drop_table("improvement_archive")
    op.drop_index("ix_mr_outcomes_repository", table_name="mr_outcomes")
    op.drop_table("mr_outcomes")
    op.drop_index("ix_factory_lessons_fingerprint", table_name="factory_lessons")
    op.drop_index("ix_factory_lessons_repository", table_name="factory_lessons")
    op.drop_table("factory_lessons")
