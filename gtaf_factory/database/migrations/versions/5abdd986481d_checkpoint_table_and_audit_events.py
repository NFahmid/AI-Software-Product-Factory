"""checkpoint table and audit event types

Adds the schema changes:

- New ``checkpoints`` table (``Checkpoint`` model): durable snapshots of
  workflow state for resumability, referencing ``workflow_state``
  (existing enum) and a new ``checkpoint_status`` enum (VALID/FAILED).
- New ``audit_event_type`` enum values: CHECKPOINT_CREATED,
  WORKFLOW_RESUMED, needed by the checkpoint/resume API layer.

Note: this migration does NOT touch the pre-existing, unrelated
``workflows.workflow_id`` unique-constraint autogenerate drift (a
side effect of the initial schema declaring both ``primary_key=True`` and
``unique=True`` on that column) — same drift already noted and left
alone in migration d1eb422a98ae; still out of scope here.

Revision ID: 5abdd986481d
Revises: d1eb422a98ae
Create Date: 2026-09-23 00:27:12.197628

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '5abdd986481d'
down_revision: str | Sequence[str] | None = 'd1eb422a98ae'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_AUDIT_EVENT_TYPE_VALUES = (
    "CHECKPOINT_CREATED",
    "WORKFLOW_RESUMED",
)


def upgrade() -> None:
    """Upgrade schema."""
    with op.get_context().autocommit_block():
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")

    op.create_table(
        'checkpoints',
        sa.Column('checkpoint_id', sa.UUID(), nullable=False),
        sa.Column('workflow_id', sa.UUID(), nullable=False),
        sa.Column(
            'state',
            # create_type=False: workflow_state already exists (created by
            # the initial migration) — this column only references it.
            postgresql.ENUM(
                'NEW', 'PM_RUNNING', 'AWAITING_PRODUCT_APPROVAL', 'PRODUCT_REJECTED',
                'APPROVED_FOR_DESIGN', 'DESIGN_RUNNING', 'DESIGN_COMPLETE',
                'READY_FOR_IMPLEMENTATION', 'ENGINEERING_RUNNING', 'CI_RUNNING',
                'REVIEW_RUNNING', 'CHANGES_REQUIRED', 'REVIEW_PASSED', 'DRAFT_MR_CREATED',
                'AWAITING_HUMAN_REVIEW', 'FAILED', 'CANCELLED',
                name='workflow_state',
                create_type=False,
            ),
            nullable=False,
        ),
        sa.Column('status', sa.Enum('VALID', 'FAILED', name='checkpoint_status'), nullable=False),
        sa.Column('artefact_refs', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('orchestrator_context', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('iteration_count', sa.Integer(), nullable=False),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column(
            'created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column(
            'updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(['workflow_id'], ['workflows.workflow_id']),
        sa.PrimaryKeyConstraint('checkpoint_id'),
    )
    op.create_index(op.f('ix_checkpoints_state'), 'checkpoints', ['state'], unique=False)
    op.create_index(op.f('ix_checkpoints_status'), 'checkpoints', ['status'], unique=False)
    op.create_index(
        op.f('ix_checkpoints_workflow_id'), 'checkpoints', ['workflow_id'], unique=False
    )


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added audit_event_type enum values — PostgreSQL
    has no ``ALTER TYPE ... DROP VALUE``; same accepted limitation as
    migration d1eb422a98ae. Does explicitly drop ``checkpoint_status`` (the enum
    type this migration itself created): unlike ``workflow_state``, which
    predates this migration and must be left alone, this table's own
    ``sa.Enum`` column does trigger an implicit ``CREATE TYPE`` on
    upgrade, and SQLAlchemy's ``drop_table`` does not automatically drop
    that type on Postgres — matching the explicit-drop pattern already
    used by the initial migration for the same reason.
    """
    op.drop_index(op.f('ix_checkpoints_workflow_id'), table_name='checkpoints')
    op.drop_index(op.f('ix_checkpoints_status'), table_name='checkpoints')
    op.drop_index(op.f('ix_checkpoints_state'), table_name='checkpoints')
    op.drop_table('checkpoints')

    bind = op.get_bind()
    postgresql.ENUM(name='checkpoint_status').drop(bind, checkfirst=True)
