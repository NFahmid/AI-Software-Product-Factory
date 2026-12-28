"""repo profile

What the repo profile step (before the PM Agent) needs to be stored:

* table ``repo_profiles``: a generated description of a target repository at one commit, shared by
  every workflow that targets that commit. Unique on
  ``(project_path, branch, commit_sha, schema_version, prompt_version)``;
* ``audit_event_type``: REPO_PROFILE_GENERATED, REPO_PROFILE_REUSED, REPO_PROFILE_SKIPPED,
  REPO_PROFILE_FAILED.

Revision ID: a5c2d8e9b134
Revises: f3b7a91c2e45
Create Date: 2026-10-11 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a5c2d8e9b134"
down_revision: str | Sequence[str] | None = "f3b7a91c2e45"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPES: tuple[str, ...] = (
    "REPO_PROFILE_GENERATED",
    "REPO_PROFILE_REUSED",
    "REPO_PROFILE_SKIPPED",
    "REPO_PROFILE_FAILED",
)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "repo_profiles",
        sa.Column("profile_id", sa.UUID(), nullable=False),
        sa.Column("project_path", sa.String(length=512), nullable=False),
        sa.Column("branch", sa.String(length=255), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.String(length=32), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=255), nullable=True),
        sa.Column("provider", sa.String(length=255), nullable=True),
        sa.Column("created_by_workflow_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["created_by_workflow_id"], ["workflows.workflow_id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("profile_id"),
        sa.UniqueConstraint(
            "project_path",
            "branch",
            "commit_sha",
            "schema_version",
            "prompt_version",
            name="uq_repo_profiles_key",
        ),
    )
    op.create_index(
        op.f("ix_repo_profiles_project_path"), "repo_profiles", ["project_path"], unique=False
    )
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as f3b7a91c2e45).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Drops the table. Does not remove the added enum values: PostgreSQL has no
    ``ALTER TYPE ... DROP VALUE``, and audit rows may already reference them (same accepted
    limitation as f3b7a91c2e45's downgrade).
    """
    op.drop_index(op.f("ix_repo_profiles_project_path"), table_name="repo_profiles")
    op.drop_table("repo_profiles")
