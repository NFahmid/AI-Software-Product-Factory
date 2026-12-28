"""risky-change gate and per-workflow cost cap (red-team fixes)

* ``workflow_state``: AWAITING_CHANGE_APPROVAL
* ``approval_type``: CHANGE_SET_APPROVAL, COST_GRANT
* ``audit_event_type``: RISKY_CHANGE_FLAGGED, CHANGE_SET_DECIDED, COST_CAP_REACHED, COST_GRANTED
* column ``workflows.cost_cap_granted_usd``

Revision ID: b9d3e6a1c482
Revises: a3c8e5f1b207
Create Date: 2026-12-11 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b9d3e6a1c482"
down_revision: str | Sequence[str] | None = "a3c8e5f1b207"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_VALUES = (
    ("workflow_state", "AWAITING_CHANGE_APPROVAL"),
    ("approval_type", "CHANGE_SET_APPROVAL"),
    ("approval_type", "COST_GRANT"),
    ("audit_event_type", "RISKY_CHANGE_FLAGGED"),
    ("audit_event_type", "CHANGE_SET_DECIDED"),
    ("audit_event_type", "COST_CAP_REACHED"),
    ("audit_event_type", "COST_GRANTED"),
)


def upgrade() -> None:
    # ALTER TYPE ... ADD VALUE cannot run inside Alembic's transaction on Postgres.
    with op.get_context().autocommit_block():
        for type_name, value in _NEW_VALUES:
            op.execute(f"ALTER TYPE {type_name} ADD VALUE IF NOT EXISTS '{value}'")
    op.add_column(
        "workflows",
        sa.Column("cost_cap_granted_usd", sa.Float(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    """Drops the column. The enum values stay: PostgreSQL cannot ``DROP VALUE``."""
    op.drop_column("workflows", "cost_cap_granted_usd")
