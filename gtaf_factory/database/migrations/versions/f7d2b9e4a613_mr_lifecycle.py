"""draft MR lifecycle: outcome states, revision approvals, review-thread storage

* ``workflow_state``: MR_MERGED, MR_CLOSED
* ``approval_type``: MR_REVISION_REQUEST, MR_COMMIT_ADOPTION
* ``artefact_type``: MR_REVIEW_FEEDBACK
* ``audit_event_type``: MR_OUTCOME_RECORDED, MR_REVISION_REQUESTED, MR_EXTERNAL_COMMIT_ADOPTED
* tables ``mr_sync_state`` and ``mr_feedback_threads``

Revision ID: f7d2b9e4a613
Revises: e8a1f4c7b392
Create Date: 2026-12-02 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f7d2b9e4a613"
down_revision: str | Sequence[str] | None = "e8a1f4c7b392"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_VALUES = (
    ("workflow_state", "MR_MERGED"),
    ("workflow_state", "MR_CLOSED"),
    ("approval_type", "MR_REVISION_REQUEST"),
    ("approval_type", "MR_COMMIT_ADOPTION"),
    ("artefact_type", "MR_REVIEW_FEEDBACK"),
    ("audit_event_type", "MR_OUTCOME_RECORDED"),
    ("audit_event_type", "MR_REVISION_REQUESTED"),
    ("audit_event_type", "MR_EXTERNAL_COMMIT_ADOPTED"),
)


def upgrade() -> None:
    # ALTER TYPE ... ADD VALUE cannot run inside Alembic's transaction on Postgres.
    with op.get_context().autocommit_block():
        for type_name, value in _NEW_VALUES:
            op.execute(f"ALTER TYPE {type_name} ADD VALUE IF NOT EXISTS '{value}'")

    op.create_table(
        "mr_sync_state",
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("mr_iid", sa.Integer(), nullable=False),
        sa.Column("mr_state", sa.String(length=32), nullable=True),
        sa.Column("last_seen_note_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_synced_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("factory_head_sha", sa.String(length=40), nullable=True),
        sa.Column("remote_head_sha", sa.String(length=40), nullable=True),
        sa.Column("pipeline_status", sa.String(length=32), nullable=True),
        sa.Column(
            "pending_adoption",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="[]",
        ),
        sa.Column("diverged", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "consumed_trigger_note_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="[]",
        ),
        sa.Column("pending_revise", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("revision_rounds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("workflow_id"),
    )
    op.create_table(
        "mr_feedback_threads",
        sa.Column("thread_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("discussion_id", sa.String(length=64), nullable=False),
        sa.Column("first_note_id", sa.Integer(), nullable=False),
        sa.Column("last_human_note_id", sa.Integer(), nullable=False),
        sa.Column("author", sa.String(length=255), nullable=False),
        sa.Column("file_path", sa.String(length=1024), nullable=True),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("resolved", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="seen"),
        sa.Column("round", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("addressed_sha", sa.String(length=40), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("thread_id"),
        sa.UniqueConstraint(
            "workflow_id", "discussion_id", name="uq_mr_feedback_threads_discussion"
        ),
    )
    op.create_index(
        op.f("ix_mr_feedback_threads_workflow_id"), "mr_feedback_threads", ["workflow_id"]
    )


def downgrade() -> None:
    """Drops the tables. The enum values stay: PostgreSQL cannot ``DROP VALUE``."""
    op.drop_index(op.f("ix_mr_feedback_threads_workflow_id"), table_name="mr_feedback_threads")
    op.drop_table("mr_feedback_threads")
    op.drop_table("mr_sync_state")
