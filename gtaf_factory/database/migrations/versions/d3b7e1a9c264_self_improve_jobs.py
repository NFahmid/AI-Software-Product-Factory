"""add the durable self-improvement job queue and judge verdicts

Revision ID: d3b7e1a9c264
Revises: c9e2a4b81d05
Create Date: 2026-11-28 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d3b7e1a9c264"
down_revision: str | Sequence[str] | None = "c9e2a4b81d05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "self_improve_jobs",
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("claimed_by", sa.String(length=120), nullable=True),
        sa.Column("heartbeat_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("result_artefact_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("job_id"),
    )
    op.create_index("ix_self_improve_jobs_workflow_id", "self_improve_jobs", ["workflow_id"])
    op.create_index("ix_self_improve_jobs_status", "self_improve_jobs", ["status"])
    op.create_index(
        "uq_self_improve_jobs_open",
        "self_improve_jobs",
        ["workflow_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status IN ('QUEUED', 'RUNNING')"),
    )

    op.create_table(
        "self_improve_verdicts",
        sa.Column("verdict_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("evaluation_artefact_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("actor", sa.String(length=200), nullable=False),
        sa.Column("verdict", sa.String(length=16), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("overrides", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("verdict_id"),
    )
    op.create_index(
        "ix_self_improve_verdicts_workflow_id", "self_improve_verdicts", ["workflow_id"]
    )
    op.create_index(
        "ix_self_improve_verdicts_evaluation_artefact_id",
        "self_improve_verdicts",
        ["evaluation_artefact_id"],
    )


def downgrade() -> None:
    op.drop_table("self_improve_verdicts")
    op.drop_table("self_improve_jobs")
