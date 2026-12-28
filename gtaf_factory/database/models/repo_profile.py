"""RepoProfile ORM model: a cached, generated description of a target repository at one commit.

Not an artefact. Artefacts belong to one workflow's traceability chain; a profile belongs to a
repository at a commit and is shared by every workflow that targets that commit. A workflow's use of
a profile is recorded in its audit trail (``REPO_PROFILE_*`` events) and on the PM execution's
``run_metadata``, never by copying the profile.

Rows are written once and never updated. The unique key includes the schema and prompt versions, so
changing either simply misses the cache and builds a new row.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class RepoProfile(Base):
    __tablename__ = "repo_profiles"
    __table_args__ = (
        UniqueConstraint(
            "project_path",
            "branch",
            "commit_sha",
            "schema_version",
            "prompt_version",
            name="uq_repo_profiles_key",
        ),
    )

    profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_path: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # sha256 of everything the language model was shown. Two commits whose relevant material is
    # identical share an analysis: a new commit costs a clone, not another model call.
    input_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # The workflow whose run built it; kept only for provenance, so deleting it does not delete
    # a profile other workflows may be using.
    created_by_workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
