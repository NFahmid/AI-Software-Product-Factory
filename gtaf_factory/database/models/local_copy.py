"""LocalCopy / LocalCopyVersion ORM models: the persistent local clones the CLI keeps, and what each
workflow left in them (``gtaf_factory.orchestrator.local_copies``).

A *local copy* is one clone of one repository's base branch in a folder of the machine the CLI runs
on; ``host`` says which machine, because the database may be shared and a folder only exists on the
machine that made it. A *version* is what one workflow left in a copy: its feature branch at the
last pushed commit, kept as local git refs. One workflow has at most one version.

The folder holds the same facts (``versions/<workflow>/version.json``), so a reset database does not
orphan the folders. Rows are kept after a delete (status ``DELETED``) for history; nothing here is
a credential, and nothing here records anything about the remote beyond names and commit ids.
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Enum, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class LocalCopyStatus(enum.StrEnum):
    ACTIVE = "ACTIVE"
    MISSING = "MISSING"  # the folder was removed outside the factory
    DELETED = "DELETED"  # deleted from the menu; the row stays for history
    # The running app left something the factory will not touch (see ``app_session``): host git
    # operations are refused until the person deletes the copy.
    QUARANTINED = "QUARANTINED"


class LocalVersionStatus(enum.StrEnum):
    IN_PROGRESS = "IN_PROGRESS"  # iterations are being followed, or the workflow awaits a person
    SAVED = "SAVED"
    DISCARDED = "DISCARDED"  # the person chose to drop it; refs and files are gone
    DELETED = "DELETED"  # removed from the menu, or its copy was deleted
    LOST = "LOST"  # the refs are missing from the folder (reconcile found it)


class LocalCopy(Base):
    __tablename__ = "local_copies"
    __table_args__ = (
        UniqueConstraint(
            "host", "gitlab_url", "project_path", "base_branch", name="uq_local_copies_identity"
        ),
        UniqueConstraint("host", "folder", name="uq_local_copies_folder"),
    )

    copy_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    host: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # NULL: the ``.env`` default repository (no saved connection).
    repo_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "repo_connections.connection_id",
            ondelete="SET NULL",
            name="fk_local_copies_repo_connection_id_repo_connections",
        ),
        nullable=True,
    )
    gitlab_url: Mapped[str] = mapped_column(String(512), nullable=False)
    project_path: Mapped[str] = mapped_column(String(512), nullable=False)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    # The directory name under the local copy root (``<project>--<branch>-<hash8>``).
    folder: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[LocalCopyStatus] = mapped_column(
        Enum(LocalCopyStatus, name="local_copy_status"),
        nullable=False,
        default=LocalCopyStatus.ACTIVE,
    )
    # The base branch head last fetched into the copy.
    base_commit_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class LocalCopyVersion(Base):
    __tablename__ = "local_copy_versions"

    version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    copy_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("local_copies.copy_id"), nullable=False, index=True
    )
    # One version per workflow.
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False, unique=True
    )
    status: Mapped[LocalVersionStatus] = mapped_column(
        Enum(LocalVersionStatus, name="local_version_status"),
        nullable=False,
        default=LocalVersionStatus.IN_PROGRESS,
    )
    story_id: Mapped[str] = mapped_column(String(32), nullable=False)
    story_title: Mapped[str] = mapped_column(String(255), nullable=False)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    # The base commit the first engineering run started from, and the version's last commit.
    baseline_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    final_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # ``[{iteration, commit_sha, ref, run_id, synced_at}]``, oldest first.
    iterations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    # The workflow's state when the person decided (or when it last synced).
    final_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mr_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
