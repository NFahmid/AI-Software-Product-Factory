"""agent execution retry count

Adds ``agent_executions.retry_count`` so the number of retried attempts of an agent's work is
part of the execution record (engineering failure handling, FR-19). Existing rows get 0.
Retries are not correction iterations: this never feeds ``workflows.iteration_count``.

Revision ID: 7c9b2f41a6d3
Revises: 175ad5e177b3
Create Date: 2026-10-05 00:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7c9b2f41a6d3"
down_revision: str | Sequence[str] | None = "175ad5e177b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "agent_executions",
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("agent_executions", "retry_count")
