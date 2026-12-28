"""WorkItemSequence ORM model: the next number for a kind of work item in one project.

Story and design ids (``US-007``, ``DS-007``) used to be written by the model, which copied the
prompt's example, so every workflow on a project produced ``US-001``. The orchestrator now assigns
them from this table: one row per (project, kind), incremented under a row lock
(``gtaf_factory.orchestrator.traceability.ids``). Not an artefact and not workflow-scoped: the number is shared
by every workflow that targets the same project.
"""

from datetime import datetime

from sqlalchemy import Integer, String, func
from sqlalchemy.dialects.postgresql import TIMESTAMP
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class WorkItemSequence(Base):
    __tablename__ = "work_item_sequences"

    project_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    # The last number handed out (0 = none yet).
    last_value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
