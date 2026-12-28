"""ValidationConfigDraft ORM model: a generated CI check list for a repository, awaiting a human.

A repository the factory has never seen has no hand-written file in ``validation_configs/``, so the
CI step would refuse to run. Onboarding drafts one from the commands the repository itself
declares (``gtaf_factory.schemas.repo_profile.ProfileFacts.validation_commands``) and stores it here, in the
factory, never in the target repository: the code under test still cannot choose its own checks,
because a person approves the draft before any engineering run uses it.

Loading order (``gtaf_factory.validation_engine.loader``): a hand-written file always wins; otherwise the latest
``APPROVED`` row whose ``content_hash`` still matches its content; otherwise the run stops and asks
for an approval.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import Enum, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class ValidationConfigStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ValidationConfigDraft(Base):
    __tablename__ = "validation_config_drafts"

    draft_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_path: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    # The YAML text, in the same format as a file under validation_configs/.
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[ValidationConfigStatus] = mapped_column(
        Enum(ValidationConfigStatus, name="validation_config_status"),
        nullable=False,
        default=ValidationConfigStatus.DRAFT,
    )
    source_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("repo_profiles.profile_id", ondelete="SET NULL"),
        nullable=True,
    )
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    #: The run of this check list in the sandbox on a fresh checkout (``gtaf_factory.orchestrator.stacks.verify
    #: .verify_check_list``), or None while it has not run.
    verification: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
