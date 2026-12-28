"""ORM model for the files a person attached to a feature request.

The bytes live in the database, not on disk: the CLI on a PC (``factory pc``) and the shared
server work on one database but not one file system. Rows are written together with the workflow
and are not changed afterwards.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class AttachmentKind(enum.StrEnum):
    IMAGE = "image"
    TEXT = "text"


class AttachmentPurpose(enum.StrEnum):
    """What the person means the file to be, so that a screenshot of a bug is never taken for
    the design to copy."""

    MOCKUP = "mockup"  # how it should look
    BUG = "bug"  # what is wrong now
    REFERENCE = "reference"  # anything else


class WorkflowAttachment(Base):
    __tablename__ = "workflow_attachments"
    __table_args__ = (
        # Both also serve the lookups by workflow.
        UniqueConstraint("workflow_id", "filename", name="uq_workflow_attachments_filename"),
        UniqueConstraint("workflow_id", "position", name="uq_workflow_attachments_position"),
    )

    attachment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workflow_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    #: A sanitised file name (ASCII letters, digits, ``._-``), unique within the workflow.
    filename: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # AttachmentKind
    purpose: Mapped[str] = mapped_column(String(16), nullable=False)  # AttachmentPurpose
    media_type: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Size and hash of ``content`` as stored (a text file is stored with secrets masked).
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Loaded only when asked for: listing a workflow's files must not pull megabytes.
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)
    #: The written description of an image, for the agents that cannot see it.
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    notes_model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    notes_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
