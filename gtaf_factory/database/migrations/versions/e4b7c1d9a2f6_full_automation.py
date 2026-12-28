"""full automation: the switch, its sessions, the backlog task queue

* tables ``automation_sessions``, ``automation_state`` (one row), ``automation_tasks``
* column ``repo_connections.automation_enabled``
* ``audit_event_type``: AUTOMATIC_DECISION

Revision ID: e4b7c1d9a2f6
Revises: b9d3e6a1c482
Create Date: 2026-12-21 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e4b7c1d9a2f6"
down_revision: str | Sequence[str] | None = "b9d3e6a1c482"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = postgresql.TIMESTAMP(timezone=True)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS 'AUTOMATIC_DECISION'")

    op.create_table(
        "automation_sessions",
        sa.Column("session_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("enabled_by", sa.String(255), nullable=False),
        sa.Column("enabled_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("disabled_by", sa.String(255), nullable=True),
        sa.Column("disabled_at", _TS, nullable=True),
        sa.Column("disabled_reason", sa.Text(), nullable=True),
        sa.Column("limits_snapshot", postgresql.JSONB(), nullable=True),
    )
    op.create_table(
        "automation_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automation_sessions.session_id"),
            nullable=True,
        ),
        sa.Column("limits", postgresql.JSONB(), nullable=True),
        sa.Column("limits_updated_by", sa.String(255), nullable=True),
        sa.Column("runner_id", sa.String(120), nullable=True),
        sa.Column("runner_heartbeat_at", _TS, nullable=True),
        sa.Column("runner_status", sa.String(255), nullable=True),
        sa.Column("updated_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_automation_state_single_row"),
    )
    op.create_table(
        "automation_tasks",
        sa.Column("task_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("clickup_task_id", sa.String(64), nullable=False, index=True),
        sa.Column("clickup_list_id", sa.String(64), nullable=True),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("url", sa.String(512), nullable=True),
        sa.Column(
            "repo_connection_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("repo_connections.connection_id"),
            nullable=True,
        ),
        sa.Column(
            "workflow_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workflows.workflow_id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
        sa.Column(
            "session_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("automation_sessions.session_id"),
            nullable=False,
        ),
        sa.Column("state", sa.String(16), nullable=False, index=True),
        sa.Column("retries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("retry_at", _TS, nullable=True),
        sa.Column("claimed_by", sa.String(120), nullable=True),
        sa.Column("heartbeat_at", _TS, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("reported_state", sa.String(16), nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", _TS, nullable=True),
    )
    op.create_index(
        "uq_automation_tasks_open",
        "automation_tasks",
        ["clickup_task_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('QUEUED', 'RUNNING', 'WAITING_RETRY')"),
    )
    op.add_column(
        "repo_connections",
        sa.Column("automation_enabled", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    """Drops the tables and the column. The enum value stays: PostgreSQL cannot ``DROP VALUE``."""
    op.drop_column("repo_connections", "automation_enabled")
    op.drop_index("uq_automation_tasks_open", table_name="automation_tasks")
    op.drop_table("automation_tasks")
    op.drop_table("automation_state")
    op.drop_table("automation_sessions")
