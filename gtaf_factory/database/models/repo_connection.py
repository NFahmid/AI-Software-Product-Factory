"""RepoConnection ORM model: a target repository the factory may work on, besides the ``.env`` one.

A connection holds only what is safe to keep in a database: where the repository is, which branch
work starts from, the bot identity commits are made with, and the outcome of the last credential
check (access levels, never a token). **No secret is ever stored here.** The GitLab tokens and any
language-model key of a connection live in the operating system's credential store
(``gtaf_factory.factory_common.secret_store``), keyed by ``connection_id``; ``tests`` assert that no column of
this table can hold one.

The ``.env`` repository is not a row: it is the default target, used whenever a workflow has no
``repo_connection_id``. A connection is never hard-deleted while workflows point at it: ``archive``
removes its secrets and sets ``archived_at``, so an old workflow can never silently fall back to
another repository.
"""

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Enum, Integer, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from gtaf_factory.database.session import Base


class LlmKeySource(enum.StrEnum):
    """Which language-model key the workflows on this connection use."""

    ENV_DEFAULT = "ENV_DEFAULT"  # the key in .env
    CONNECTION = "CONNECTION"  # a key stored for this connection in the credential store


class RepoConnection(Base):
    __tablename__ = "repo_connections"
    __table_args__ = (
        UniqueConstraint("gitlab_url", "project_path", name="uq_repo_connections_target"),
    )

    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    label: Mapped[str] = mapped_column(String(100), nullable=False)
    gitlab_url: Mapped[str] = mapped_column(String(512), nullable=False)
    project_path: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    # GitLab's numeric id, recorded at the first successful check: a token is only ever accepted
    # for this connection when it resolves to the same project.
    gitlab_project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    bot_name: Mapped[str] = mapped_column(String(200), nullable=False)
    bot_email: Mapped[str] = mapped_column(String(200), nullable=False)
    llm_key_source: Mapped[LlmKeySource] = mapped_column(
        Enum(LlmKeySource, name="llm_key_source"),
        nullable=False,
        default=LlmKeySource.ENV_DEFAULT,
    )
    # A person confirmed the factory may push branches and open Draft MRs here (the equivalent of
    # being on ENGINEERING_ALLOWED_PROJECTS).
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    approved_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    # The last credential check: access level per token kind and when it ran. Never a token.
    verification: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    archived_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    #: Full automation may take this repository's ClickUp backlog tasks (a person turned it on).
    automation_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
