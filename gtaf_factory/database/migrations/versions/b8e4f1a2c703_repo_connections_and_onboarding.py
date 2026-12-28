"""repo connections and onboarding

What choosing a target repository in the CLI and the mandatory onboarding step need stored:

* table ``repo_connections``: a repository the factory may work on besides the ``.env`` one. Only
  non-secret metadata; tokens live in the operating system's credential store;
* table ``validation_config_drafts``: a generated CI check list waiting for (or holding) a human
  decision;
* ``workflows.repo_connection_id`` (NULL = the ``.env`` default) and ``workflows.repo_profile_id``
  (the profile every agent of the workflow is given);
* ``repo_profiles.input_hash``: reuse an analysis when the material the model saw is unchanged;
* ``audit_event_type``: REPO_PROFILE_PINNED, VALIDATION_CONFIG_DRAFTED, VALIDATION_CONFIG_DECIDED.

Revision ID: b8e4f1a2c703
Revises: a5c2d8e9b134
Create Date: 2026-10-11 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b8e4f1a2c703"
down_revision: str | Sequence[str] | None = "a5c2d8e9b134"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPES: tuple[str, ...] = (
    "REPO_PROFILE_PINNED",
    "VALIDATION_CONFIG_DRAFTED",
    "VALIDATION_CONFIG_DECIDED",
)

llm_key_source = postgresql.ENUM("ENV_DEFAULT", "CONNECTION", name="llm_key_source")
validation_config_status = postgresql.ENUM(
    "DRAFT", "APPROVED", "REJECTED", name="validation_config_status"
)


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    llm_key_source.create(bind, checkfirst=True)
    validation_config_status.create(bind, checkfirst=True)

    op.create_table(
        "repo_connections",
        sa.Column("connection_id", sa.UUID(), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("gitlab_url", sa.String(length=512), nullable=False),
        sa.Column("project_path", sa.String(length=512), nullable=False),
        sa.Column("gitlab_project_id", sa.Integer(), nullable=True),
        sa.Column("base_branch", sa.String(length=255), nullable=False),
        sa.Column("bot_name", sa.String(length=200), nullable=False),
        sa.Column("bot_email", sa.String(length=200), nullable=False),
        sa.Column(
            "llm_key_source",
            postgresql.ENUM(name="llm_key_source", create_type=False),
            nullable=False,
        ),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("approved_by", sa.String(length=255), nullable=True),
        sa.Column("approved_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("verification", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("last_verified_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("archived_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("connection_id"),
        sa.UniqueConstraint("gitlab_url", "project_path", name="uq_repo_connections_target"),
    )
    op.create_index(
        op.f("ix_repo_connections_project_path"),
        "repo_connections",
        ["project_path"],
        unique=False,
    )

    op.create_table(
        "validation_config_drafts",
        sa.Column("draft_id", sa.UUID(), nullable=False),
        sa.Column("project_path", sa.String(length=512), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(name="validation_config_status", create_type=False),
            nullable=False,
        ),
        sa.Column("source_profile_id", sa.UUID(), nullable=True),
        sa.Column("decided_by", sa.String(length=255), nullable=True),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["source_profile_id"], ["repo_profiles.profile_id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("draft_id"),
    )
    op.create_index(
        op.f("ix_validation_config_drafts_project_path"),
        "validation_config_drafts",
        ["project_path"],
        unique=False,
    )

    op.add_column("workflows", sa.Column("repo_connection_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_workflows_repo_connection_id_repo_connections",
        "workflows",
        "repo_connections",
        ["repo_connection_id"],
        ["connection_id"],
    )
    op.add_column("workflows", sa.Column("repo_profile_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        "fk_workflows_repo_profile_id_repo_profiles",
        "workflows",
        "repo_profiles",
        ["repo_profile_id"],
        ["profile_id"],
        ondelete="SET NULL",
    )

    op.add_column("repo_profiles", sa.Column("input_hash", sa.String(length=64), nullable=True))
    op.create_index(
        op.f("ix_repo_profiles_input_hash"), "repo_profiles", ["input_hash"], unique=False
    )

    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as a5c2d8e9b134).
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added audit enum values (PostgreSQL has no ``ALTER TYPE ... DROP VALUE``;
    same accepted limitation as a5c2d8e9b134).
    """
    op.drop_index(op.f("ix_repo_profiles_input_hash"), table_name="repo_profiles")
    op.drop_column("repo_profiles", "input_hash")
    op.drop_constraint(
        "fk_workflows_repo_profile_id_repo_profiles", "workflows", type_="foreignkey"
    )
    op.drop_column("workflows", "repo_profile_id")
    op.drop_constraint(
        "fk_workflows_repo_connection_id_repo_connections", "workflows", type_="foreignkey"
    )
    op.drop_column("workflows", "repo_connection_id")
    op.drop_index(
        op.f("ix_validation_config_drafts_project_path"), table_name="validation_config_drafts"
    )
    op.drop_table("validation_config_drafts")
    op.drop_index(op.f("ix_repo_connections_project_path"), table_name="repo_connections")
    op.drop_table("repo_connections")
    validation_config_status.drop(op.get_bind(), checkfirst=True)
    llm_key_source.drop(op.get_bind(), checkfirst=True)
