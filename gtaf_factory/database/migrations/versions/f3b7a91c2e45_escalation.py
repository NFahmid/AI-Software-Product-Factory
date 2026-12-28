"""escalation

What the iteration limit and the human-intervention path need to be stored (FR-12, NFR-09):

* ``workflow_state``: HUMAN_INTERVENTION_REQUIRED (non-terminal; left only by a human's decision);
* ``artefact_type``: ESCALATION_REPORT (the deterministic report stored on escalation);
* ``approval_type``: INTERVENTION_RESOLUTION (a human's decision on an escalated workflow);
* ``audit_event_type``: LOOP_LIMIT_REACHED, ESCALATION_ENTERED, INTERVENTION_RESOLVED,
  ITERATIONS_GRANTED;
* ``workflows.granted_iterations`` (integer, NOT NULL, default 0): extra engineering runs a human
  granted on top of the policy's limit. Existing rows get 0.

Revision ID: f3b7a91c2e45
Revises: e91b3c5a7d20
Create Date: 2026-10-10 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "f3b7a91c2e45"
down_revision: str | Sequence[str] | None = "e91b3c5a7d20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_ENUM_VALUES: tuple[tuple[str, str], ...] = (
    ("workflow_state", "HUMAN_INTERVENTION_REQUIRED"),
    ("artefact_type", "ESCALATION_REPORT"),
    ("approval_type", "INTERVENTION_RESOLUTION"),
    ("audit_event_type", "LOOP_LIMIT_REACHED"),
    ("audit_event_type", "ESCALATION_ENTERED"),
    ("audit_event_type", "INTERVENTION_RESOLVED"),
    ("audit_event_type", "ITERATIONS_GRANTED"),
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "workflows",
        sa.Column("granted_iterations", sa.Integer(), nullable=False, server_default="0"),
    )
    # ALTER TYPE ... ADD VALUE cannot run inside the transaction block Alembic wraps
    # migrations in on Postgres, so autocommit each one (same pattern as d1eb422a98ae).
    with op.get_context().autocommit_block():
        for enum_name, value in NEW_ENUM_VALUES:
            op.execute(f"ALTER TYPE {enum_name} ADD VALUE IF NOT EXISTS '{value}'")


def downgrade() -> None:
    """Downgrade schema.

    Drops the column. Does not remove the added enum values: PostgreSQL has no
    ``ALTER TYPE ... DROP VALUE``, and rows may already reference them by the time a downgrade
    runs (same accepted limitation as d1eb422a98ae's downgrade).
    """
    op.drop_column("workflows", "granted_iterations")
