"""stack proposals

The sandbox files drafted for a target repository's tech stack the factory did not support yet
(``gtaf_factory.orchestrator.stacks``): table ``stack_proposals``, awaiting a person, then written, built and
verified.

Revision ID: a7f3c2d91e48
Revises: e6c9a3b1d572
Create Date: 2026-10-27 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a7f3c2d91e48"
down_revision: str | Sequence[str] | None = "e6c9a3b1d572"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

stack_proposal_status = postgresql.ENUM(
    "DRAFT",
    "APPROVED",
    "APPLIED",
    "VERIFIED",
    "REJECTED",
    "FAILED",
    name="stack_proposal_status",
)


def upgrade() -> None:
    """Upgrade schema."""
    bind = op.get_bind()
    stack_proposal_status.create(bind, checkfirst=True)
    op.create_table(
        "stack_proposals",
        sa.Column("proposal_id", sa.UUID(), nullable=False),
        sa.Column("project_path", sa.String(length=512), nullable=False),
        sa.Column("workflow_id", sa.UUID(), nullable=True),
        sa.Column("source_profile_id", sa.UUID(), nullable=True),
        sa.Column(
            "status",
            postgresql.ENUM(name="stack_proposal_status", create_type=False),
            nullable=False,
        ),
        sa.Column("bundle_id", sa.String(length=64), nullable=False),
        sa.Column("image", sa.String(length=200), nullable=False),
        sa.Column("needed", postgresql.JSONB(), nullable=False),
        sa.Column("added", postgresql.JSONB(), nullable=False),
        sa.Column("manifest", postgresql.JSONB(), nullable=False),
        sa.Column("files", postgresql.JSONB(), nullable=False),
        sa.Column("files_hash", sa.String(length=64), nullable=False),
        sa.Column("diff", sa.Text(), nullable=False),
        sa.Column("summary", postgresql.JSONB(), nullable=False),
        sa.Column("findings", postgresql.JSONB(), nullable=False),
        sa.Column("refusals", postgresql.JSONB(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("usage", postgresql.JSONB(), nullable=True),
        sa.Column("verification", postgresql.JSONB(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.String(length=255), nullable=True),
        sa.Column("decided_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("applied_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("verified_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["workflow_id"], ["workflows.workflow_id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["source_profile_id"], ["repo_profiles.profile_id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("proposal_id"),
    )
    op.create_index(
        op.f("ix_stack_proposals_project_path"), "stack_proposals", ["project_path"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_stack_proposals_project_path"), table_name="stack_proposals")
    op.drop_table("stack_proposals")
    stack_proposal_status.drop(op.get_bind(), checkfirst=True)
