"""artefact types, audit event types and execution link

Adds the schema changes:

- New ``artefact_type`` enum values: EPIC, ACCEPTANCE_CRITERIA,
  ENGINEERING_TASK, CODE_EXECUTION_RESULT, MERGE_REQUEST, and the
  REVIEW -> REVIEW_REPORT rename (added as a new value; the old REVIEW
  value is left in place rather than dropped, since PostgreSQL cannot
  drop a single enum value and no existing row used it).
- New ``audit_event_type`` enum values needed by ``AuditService`` /
  ``ArtefactService`` / the state machine's audit hook.
- ``artefacts.execution_id``: optional FK to ``agent_executions``,
  linking an artefact to the ``AgentExecution`` that produced it.

Note: this migration does NOT touch the pre-existing, unrelated
``workflows.workflow_id`` unique-constraint autogenerate drift (a
side effect of the initial schema declaring both ``primary_key=True`` and
``unique=True`` on that column) — a cosmetic issue, out of scope here.

Revision ID: d1eb422a98ae
Revises: 4df97d0f4421
Create Date: 2026-09-22 23:53:34.847231

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd1eb422a98ae'
down_revision: str | Sequence[str] | None = '4df97d0f4421'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_ARTEFACT_TYPE_VALUES = (
    "EPIC",
    "ACCEPTANCE_CRITERIA",
    "ENGINEERING_TASK",
    "CODE_EXECUTION_RESULT",
    "REVIEW_REPORT",
    "MERGE_REQUEST",
)

NEW_AUDIT_EVENT_TYPE_VALUES = (
    "STATE_TRANSITIONED",
    "ARTEFACT_CREATED",
    "ARTEFACT_VERSION_CREATED",
    "ARTEFACT_LINKED",
    "AGENT_EXECUTION_STARTED",
    "AGENT_EXECUTION_COMPLETED",
    "AGENT_EXECUTION_FAILED",
    "CODE_GENERATED",
    "TEST_EXECUTED",
    "REVIEW_COMPLETED",
    "BRANCH_CREATED",
    "MR_CREATED",
)


def upgrade() -> None:
    """Upgrade schema."""
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block
    # Alembic wraps migrations in by default on Postgres, so autocommit
    # each ADD VALUE individually.
    with op.get_context().autocommit_block():
        for value in NEW_ARTEFACT_TYPE_VALUES:
            op.execute(f"ALTER TYPE artefact_type ADD VALUE IF NOT EXISTS '{value}'")
        for value in NEW_AUDIT_EVENT_TYPE_VALUES:
            op.execute(f"ALTER TYPE audit_event_type ADD VALUE IF NOT EXISTS '{value}'")

    op.add_column('artefacts', sa.Column('execution_id', sa.UUID(), nullable=True))
    op.create_index(
        op.f('ix_artefacts_execution_id'), 'artefacts', ['execution_id'], unique=False
    )
    op.create_foreign_key(
        'fk_artefacts_execution_id_agent_executions',
        'artefacts',
        'agent_executions',
        ['execution_id'],
        ['execution_id'],
    )


def downgrade() -> None:
    """Downgrade schema.

    Does not remove the added enum values: PostgreSQL has no
    ``ALTER TYPE ... DROP VALUE``, and rows may already reference them
    by the time a downgrade runs. This mirrors the project's existing
    accepted limitation for enum growth (see the initial migration's
    downgrade, which handles whole-type drops for its own additions
    but was never asked to remove individual values).
    """
    op.drop_constraint(
        'fk_artefacts_execution_id_agent_executions', 'artefacts', type_='foreignkey'
    )
    op.drop_index(op.f('ix_artefacts_execution_id'), table_name='artefacts')
    op.drop_column('artefacts', 'execution_id')
