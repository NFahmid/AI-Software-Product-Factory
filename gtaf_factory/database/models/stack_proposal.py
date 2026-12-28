"""StackProposal ORM model: the sandbox files drafted for a tech stack the factory did not support.

A target repository whose stack the sandbox lacks (``gtaf_factory.orchestrator.stacks``) gets a proposal: the
files to add under ``sandbox/`` (toolchains and one image bundle), what they widen, and the
detected stack they were made for. It is stored here, in the factory's database, and written into
the factory's repository only after a person approves exactly these files (``content_hash`` ties the
approval to them). Then the person builds the image, and the factory verifies it in the sandbox.

``DRAFT -> APPROVED -> APPLIED -> VERIFIED``; a person can reject a draft, and a failed
verification ends in ``FAILED`` (a new proposal can follow it).
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Enum, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class StackProposalStatus(enum.StrEnum):
    DRAFT = "DRAFT"
    APPROVED = "APPROVED"
    APPLIED = "APPLIED"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


class StackProposal(Base):
    __tablename__ = "stack_proposals"

    proposal_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    project_path: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    workflow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workflows.workflow_id", ondelete="SET NULL"), nullable=True
    )
    source_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("repo_profiles.profile_id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[StackProposalStatus] = mapped_column(
        Enum(StackProposalStatus, name="stack_proposal_status"),
        nullable=False,
        default=StackProposalStatus.DRAFT,
    )
    bundle_id: Mapped[str] = mapped_column(String(64), nullable=False)
    image: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The toolchain ids the repository needs, and the ones this proposal adds.
    needed: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    added: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    #: The detected ``StackManifest`` (closed vocabularies only) the proposal answers.
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: ``{relative path under sandbox/: text}``.
    files: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False)
    files_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    diff: Mapped[str] = mapped_column(Text, nullable=False)
    #: What it widens: executables, registries, languages (``gtaf_factory.stacks.proposal.summarize``).
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: ``gtaf_factory.stacks.validate`` warnings for the reviewer, and the model's refusal history.
    findings: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    refusals: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Model, prompt version, tokens and cost of the drafting (``None`` when no model was used).
    usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    #: The outcome of verifying the built image in the sandbox.
    verification: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
