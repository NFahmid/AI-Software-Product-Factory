"""audit event sequence column for chronological ordering

Adds ``audit_events.sequence``, a database-generated identity column used
as the audit trail's true chronological ordering key.

Why: ``AuditEvent.timestamp`` uses ``server_default=func.now()``, and
PostgreSQL's ``now()`` returns the SAME value for every statement inside
one transaction (transaction-start time, not statement-execution time).
Several audit events are routinely written in a single transaction (e.g.
``WorkflowService.create_workflow`` writes WORKFLOW_CREATED,
ARTEFACT_CREATED, and CHECKPOINT_CREATED together), so ``timestamp`` alone
cannot order them, and ``event_id`` (a random UUID) doesn't correlate with
insertion order either — this was caught during manual testing,
where a workflow-creation-then-approval flow produced audit events whose
`(timestamp, event_id)` order did not match actual insertion order. An
identity column guarantees strictly increasing values in true insertion
order regardless of transaction timing.

Note: this migration does NOT touch the pre-existing, unrelated
``workflows.workflow_id`` unique-constraint autogenerate drift — same
drift already noted and left alone in the two previous
migrations; still out of scope here.

Revision ID: 3264178f6496
Revises: 5abdd986481d
Create Date: 2026-09-23 00:30:20.590795

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '3264178f6496'
down_revision: str | Sequence[str] | None = '5abdd986481d'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'audit_events',
        sa.Column('sequence', sa.BigInteger(), sa.Identity(always=True), nullable=False),
    )
    op.create_index(
        op.f('ix_audit_events_sequence'), 'audit_events', ['sequence'], unique=True
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_audit_events_sequence'), table_name='audit_events')
    op.drop_column('audit_events', 'sequence')
