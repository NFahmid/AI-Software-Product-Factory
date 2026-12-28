"""local copies

What the CLI's persistent local copies of a repository need stored (``gtaf_factory.orchestrator.local_copies``):

* table ``local_copies``: one clone of one repository's base branch on one machine (``host``);
* table ``local_copy_versions``: what one workflow left in a copy (one row per workflow);
* ``audit_event_type``: LOCAL_COPY_SYNCED, LOCAL_VERSION_SAVED, LOCAL_VERSION_DISCARDED,
  LOCAL_VERSION_DELETED.

Revision ID: d4a7c1e9b236
Revises: c9d2e7a4b516
Create Date: 2026-10-19 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d4a7c1e9b236"
down_revision: str | Sequence[str] | None = "c9d2e7a4b516"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPES: tuple[str, ...] = (
    "LOCAL_COPY_SYNCED",
    "LOCAL_VERSION_SAVED",
    "LOCAL_VERSION_DISCARDED",
    "LOCAL_VERSION_DELETED",
)

local_copy_status = postgresql.ENUM("ACTIVE", "MISSING", "DELETED", name="local_copy_status")
local_version_status = postgresql.ENUM(
    "IN_PROGRESS", "SAVED", "DISCARDED", "DELETED", "LOST", name="local_version_status"
)


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    local_copy_status.create(bind, checkfirst=True)
    local_version_status.create(bind, checkfirst=True)

    op.create_table(
        "local_copies",
        sa.Column("copy_id", sa.UUID(), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("repo_connection_id", sa.UUID(), nullable=True),
        sa.Column("gitlab_url", sa.String(length=512), nullable=False),
        sa.Column("project_path", sa.String(length=512), nullable=False),
        sa.Column("base_branch", sa.String(length=255), nullable=False),
        sa.Column("folder", sa.String(length=255), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(name="local_copy_status", create_type=False),
            nullable=False,
        ),
        sa.Column("base_commit_sha", sa.String(length=40), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_used_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["repo_connection_id"],
            ["repo_connections.connection_id"],
            name="fk_local_copies_repo_connection_id_repo_connections",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("copy_id"),
        sa.UniqueConstraint(
            "host", "gitlab_url", "project_path", "base_branch", name="uq_local_copies_identity"
        ),
        sa.UniqueConstraint("host", "folder", name="uq_local_copies_folder"),
    )
    op.create_index(op.f("ix_local_copies_host"), "local_copies", ["host"], unique=False)

    op.create_table(
        "local_copy_versions",
        sa.Column("version_id", sa.UUID(), nullable=False),
        sa.Column("copy_id", sa.UUID(), nullable=False),
        sa.Column("workflow_id", sa.UUID(), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(name="local_version_status", create_type=False),
            nullable=False,
        ),
        sa.Column("story_id", sa.String(length=32), nullable=False),
        sa.Column("story_title", sa.String(length=255), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("baseline_sha", sa.String(length=40), nullable=True),
        sa.Column("final_sha", sa.String(length=40), nullable=True),
        sa.Column(
            "iterations",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("final_state", sa.String(length=64), nullable=True),
        sa.Column("mr_url", sa.String(length=512), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("decided_by", sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(["copy_id"], ["local_copies.copy_id"]),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"]),
        sa.PrimaryKeyConstraint("version_id"),
        sa.UniqueConstraint("workflow_id"),
    )
    op.create_index(
        op.f("ix_local_copy_versions_copy_id"), "local_copy_versions", ["copy_id"], unique=False
    )

    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as b8e4f1a2c703).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added audit enum values (PostgreSQL has no ``ALTER TYPE ... DROP VALUE``;
    same accepted limitation as b8e4f1a2c703).
    """
    op.drop_index(op.f("ix_local_copy_versions_copy_id"), table_name="local_copy_versions")
    op.drop_table("local_copy_versions")
    op.drop_index(op.f("ix_local_copies_host"), table_name="local_copies")
    op.drop_table("local_copies")
    local_version_status.drop(op.get_bind(), checkfirst=True)
    local_copy_status.drop(op.get_bind(), checkfirst=True)
