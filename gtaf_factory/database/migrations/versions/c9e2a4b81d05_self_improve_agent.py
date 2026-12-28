"""add self-improvement artefacts and findings queue

Revision ID: c9e2a4b81d05
Revises: f4b8c2d96a31
Create Date: 2026-11-27 22:25:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c9e2a4b81d05"
down_revision: str | Sequence[str] | None = "f4b8c2d96a31"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for value in ("EVALUATION_REPORT", "IMPROVEMENT_PROPOSAL", "SELF_IMPROVEMENT_RUN"):
        op.execute(sa.text(f"ALTER TYPE artefact_type ADD VALUE IF NOT EXISTS '{value}'"))

    op.create_table(
        "self_improve_findings",
        sa.Column("finding_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("evaluation_artefact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("repository", sa.String(length=600), nullable=False),
        sa.Column("root_cause_category", sa.String(length=120), nullable=False),
        sa.Column("blamed_stage", sa.String(length=32), nullable=False),
        sa.Column("fix_tier", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=24), nullable=False),
        sa.Column("headline", sa.String(length=300), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("proposal_artefact_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("mr_url", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("finding_id"),
    )
    op.create_index(
        "ix_self_improve_findings_workflow_id", "self_improve_findings", ["workflow_id"]
    )
    op.create_index("ix_self_improve_findings_repository", "self_improve_findings", ["repository"])
    op.create_index(
        "ix_self_improve_findings_root_cause_category",
        "self_improve_findings",
        ["root_cause_category"],
    )
    op.create_index("ix_self_improve_findings_status", "self_improve_findings", ["status"])


def downgrade() -> None:
    op.drop_table("self_improve_findings")
