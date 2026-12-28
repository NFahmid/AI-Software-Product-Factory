"""Plain data and typed errors of the local copy service.

Nothing here is an ORM object: the CLI keeps these across sessions and screens, and the service
returns them instead of rows that belong to a database session that has closed.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from gtaf_factory.orchestrator.local_copies.config import resolve_local_copy_root

GIB = 1024**3


class LocalCopyError(Exception):
    """A menu action cannot be done; the message is for the person at the terminal."""


class LocalEditsError(LocalCopyError):
    """The working tree holds a person's edits, which no action may overwrite silently."""

    def __init__(self, files: list[str]) -> None:
        self.files = files
        super().__init__(
            f"the local copy has {len(files)} edited file(s): " + ", ".join(files[:5])
            if files
            else "the local copy has local edits"
        )


class LocalCopyNotFoundError(LocalCopyError):
    pass


class VersionNotFoundError(LocalCopyError):
    pass


class LocalCopyUnavailableError(LocalCopyError):
    """Git operations are needed but the repository's credentials or settings are not at hand."""


@dataclass(frozen=True)
class CopyIdentity:
    """Which local copy a workflow belongs in: one per repository and base branch."""

    gitlab_url: str
    project_path: str
    base_branch: str
    repo_connection_id: uuid.UUID | None = None


@dataclass(frozen=True)
class LocalCopyConfig:
    enabled: bool
    root: Path
    soft_limit_bytes: int = 5 * GIB

    @classmethod
    def from_settings(cls, settings: Any) -> LocalCopyConfig:
        """From ``gtaf_factory.database.config.Settings`` (``local_copy_*``); the root is made absolute."""
        return cls(
            enabled=bool(settings.local_copy_enabled),
            root=resolve_local_copy_root(settings.local_copy_root),
            soft_limit_bytes=int(float(settings.local_copy_soft_limit_gb) * GIB),
        )


class PrepareStatus(enum.StrEnum):
    READY = "READY"
    NEEDS_DECISION = "NEEDS_DECISION"  # the person edited files in the copy
    BUSY = "BUSY"  # another workflow holds the copy
    DISABLED = "DISABLED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class PrepareOutcome:
    status: PrepareStatus
    reason: str | None = None
    copy_id: uuid.UUID | None = None
    path: Path | None = None
    created: bool = False
    head_sha: str | None = None
    #: Tracked files the person edited (``NEEDS_DECISION``).
    edited_files: list[str] = field(default_factory=list)
    holder: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class SyncStatus(enum.StrEnum):
    SYNCED = "SYNCED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class SyncOutcome:
    status: SyncStatus
    reason: str | None = None
    iteration: int | None = None
    commit_sha: str | None = None
    version_id: uuid.UUID | None = None
    #: The working tree was moved to the iteration's commit (not when the person's edits are there).
    checked_out: bool = False
    path: Path | None = None


@dataclass(frozen=True)
class VersionInfo:
    version_id: uuid.UUID
    copy_id: uuid.UUID
    workflow_id: uuid.UUID
    status: str
    story_id: str
    story_title: str
    branch: str
    baseline_sha: str | None
    final_sha: str | None
    iterations: list[dict[str, Any]]
    final_state: str | None
    mr_url: str | None
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None


@dataclass(frozen=True)
class CopyInfo:
    copy_id: uuid.UUID
    host: str
    repo_connection_id: uuid.UUID | None
    gitlab_url: str
    project_path: str
    base_branch: str
    folder: str
    path: Path
    status: str
    base_commit_sha: str | None
    created_at: datetime
    last_used_at: datetime
    size_bytes: int | None = None
    saved_versions: int = 0
    in_progress_versions: int = 0
    #: Who holds the copy right now (None: nobody).
    busy_by: dict[str, Any] | None = None

    @property
    def missing(self) -> bool:
        return self.status == "MISSING"

    @property
    def quarantined(self) -> bool:
        return self.status == "QUARANTINED"


@dataclass(frozen=True)
class CleanupReport:
    removed_missing: int = 0
    removed_leftovers: int = 0
    total_size_bytes: int = 0
    notes: list[str] = field(default_factory=list)
