"""Where the review viewer gets a file list and a file's diff from.

One interface answers "the files of iteration *n* against the base or the previous iteration" and
"the files between two versions of a copy", from the best source there is:

1. **The local copy** (``LocalCopyDiffs``): ``git diff`` between commits the copy holds (the
   phase 1 refs). Offline, fast, and it can compare any two iterations or versions.
2. **Stored data** (``StoredDiffs``, supplied by the CLI): the file list every engineering run
   stores and the patch text kept with a failed run or read from the pushed branch through the
   read-only diff source the Reviewer uses. Only "against the base" is possible there. This is what
   workflows from before local copies still get.

A reason a source could not answer is carried in ``note`` so the page can say so; nothing here
raises for a missing source, only ``DiffUnavailable`` when no source can answer at all.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
)
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig

if TYPE_CHECKING:
    from gtaf_factory.integrations.gitlab.service import GitLabService

MAX_FILE_PATCH_BYTES = 400_000
BASE = "base"
PREVIOUS = "previous"
AGAINST = (BASE, PREVIOUS)


class DiffUnavailable(Exception):
    """No source can show this diff; the message says why."""


@dataclass(frozen=True)
class DiffFile:
    path: str
    status: str  # added | modified | deleted | renamed
    additions: int
    deletions: int
    old_path: str | None = None
    binary: bool = False


@dataclass(frozen=True)
class FilesResult:
    files: list[DiffFile]
    source: str  # local | stored
    against: str
    note: str | None = None
    older_sha: str | None = None
    newer_sha: str | None = None


@dataclass(frozen=True)
class PatchResult:
    patch: str
    truncated: bool = False
    source: str = "local"
    note: str | None = None


class StoredDiffs(Protocol):
    """The CLI's offline view: the stored file list and, on demand, the patch text."""

    def files(self, workflow_id: uuid.UUID, iteration: int) -> FilesResult | None: ...

    def patch(self, workflow_id: uuid.UUID, iteration: int, path: str) -> PatchResult | None: ...


@dataclass
class _Resolved:
    """Two commits of a copy to diff, found without touching git."""

    layout: CopyLayout
    connection_id: uuid.UUID | None
    older: str
    newer: str
    note: str | None = None


class LocalCopyDiffs:
    """``DiffProvider`` over local copies, falling back to ``StoredDiffs``."""

    def __init__(
        self,
        session: Callable[[], AbstractContextManager[Session]],
        config: LocalCopyConfig | None,
        *,
        host: str,
        gitlab_for: Callable[[uuid.UUID | None], GitLabService],
        stored: StoredDiffs | None = None,
    ) -> None:
        self._session = session
        self._config = config
        self._host = host
        self._gitlab_for = gitlab_for
        self._stored = stored
        self._gitlabs: dict[uuid.UUID | None, GitLabService] = {}

    @property
    def root(self) -> Path:
        """The local copy root (``Path('.')`` when local copies are off in this session)."""
        return self._config.root if self._config is not None else Path(".")

    # ----- resolving commits (database and folder only) ----------------------------------------

    def _gitlab(self, connection_id: uuid.UUID | None) -> GitLabService:
        if connection_id not in self._gitlabs:
            try:
                self._gitlabs[connection_id] = self._gitlab_for(connection_id)
            except Exception as exc:  # noqa: BLE001 - credentials missing, a broken .env, ...
                raise DiffUnavailable(
                    f"git is not available for this copy ({type(exc).__name__})"
                ) from exc
        return self._gitlabs[connection_id]

    def _layout(self, copy: LocalCopy) -> CopyLayout | None:
        if self._config is None or copy.host != self._host:
            return None  # local copies are off in this session, or the folder is on another machine
        if copy.status is not LocalCopyStatus.ACTIVE:
            return None
        layout = CopyLayout(self._config.root, copy.folder)
        return layout if (layout.repo / ".git").is_dir() else None

    def _resolve_iteration(
        self, workflow_id: uuid.UUID, iteration: int, against: str
    ) -> _Resolved | str:
        """``_Resolved``, or the reason the local copy cannot answer."""
        with self._session() as db:
            version = db.scalars(
                select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
            ).first()
            if version is None:
                return "this workflow has no local copy"
            if version.status not in (LocalVersionStatus.IN_PROGRESS, LocalVersionStatus.SAVED):
                return f"its local version is {version.status.value.lower()}"
            copy = db.get(LocalCopy, version.copy_id)
            layout = self._layout(copy) if copy is not None else None
            if copy is None or layout is None:
                return "its local copy is not on this machine or its folder is missing"
            shas = {int(i["iteration"]): str(i["commit_sha"]) for i in version.iterations or []}
            if iteration not in shas:
                return f"iteration {iteration} was not fetched into the local copy"
            newer = shas[iteration]
            if against == PREVIOUS and iteration > 1 and (iteration - 1) in shas:
                older: str | None = shas[iteration - 1]
            elif against == PREVIOUS and iteration > 1:
                return f"iteration {iteration - 1} was not fetched into the local copy"
            else:
                older = version.baseline_sha
            if older is None:
                return "the baseline commit is not in the local copy"
            return _Resolved(layout, copy.repo_connection_id, older, newer)

    def _resolve_versions(self, version_id: uuid.UUID, other_id: uuid.UUID) -> _Resolved:
        with self._session() as db:
            first = db.get(LocalCopyVersion, version_id)
            second = db.get(LocalCopyVersion, other_id)
            if first is None or second is None:
                raise DiffUnavailable("no such version")
            if first.copy_id != second.copy_id:
                raise DiffUnavailable("the two versions are in different local copies")
            copy = db.get(LocalCopy, first.copy_id)
            layout = self._layout(copy) if copy is not None else None
            if copy is None or layout is None:
                raise DiffUnavailable("the local copy is not on this machine or is missing")
            shas = []
            for version in (first, second):
                if version.status not in (LocalVersionStatus.IN_PROGRESS, LocalVersionStatus.SAVED):
                    raise DiffUnavailable(
                        f"the version of {version.story_id} is {version.status.value.lower()}"
                    )
                sha = version.final_sha or (
                    str(version.iterations[-1]["commit_sha"]) if version.iterations else None
                )
                if sha is None:
                    raise DiffUnavailable(f"the version of {version.story_id} has no commit")
                shas.append(sha)
            return _Resolved(layout, copy.repo_connection_id, shas[0], shas[1])

    # ----- git (the copy) ----------------------------------------------------------------------

    def _files_between(self, resolved: _Resolved, against: str) -> FilesResult:
        git = self._gitlab(resolved.connection_id)
        ws = resolved.layout.workspace("viewer")
        for sha in (resolved.older, resolved.newer):
            if not git.commit_exists(ws, sha):
                raise DiffUnavailable("a commit is no longer in the local copy")
        files = [
            DiffFile(
                path=f.path,
                status=f.status.value,
                additions=f.additions,
                deletions=f.deletions,
                old_path=f.old_path,
                binary=f.is_binary,
            )
            for f in git.changed_files_between(ws, resolved.older, resolved.newer)
        ]
        return FilesResult(
            files=files,
            source="local",
            against=against,
            older_sha=resolved.older,
            newer_sha=resolved.newer,
        )

    def _patch_between(self, resolved: _Resolved, files: list[DiffFile], path: str) -> PatchResult:
        entry = next((f for f in files if f.path == path), None)
        if entry is None:
            raise DiffUnavailable("that file is not among the changed files")
        git = self._gitlab(resolved.connection_id)
        ws = resolved.layout.workspace("viewer")
        paths = [p for p in (entry.old_path, entry.path) if p]
        text = git.diff_between(
            ws, resolved.older, resolved.newer, MAX_FILE_PATCH_BYTES + 1, paths=paths
        )
        truncated = len(text.encode("utf-8", "ignore")) > MAX_FILE_PATCH_BYTES
        if truncated:
            text = text.encode("utf-8", "ignore")[:MAX_FILE_PATCH_BYTES].decode("utf-8", "ignore")
        return PatchResult(text, truncated, "local")

    # ----- the interface -----------------------------------------------------------------------

    def files(self, workflow_id: uuid.UUID, iteration: int, against: str) -> FilesResult:
        if against not in AGAINST:
            raise DiffUnavailable("against must be 'base' or 'previous'")
        resolved = self._resolve_iteration(workflow_id, iteration, against)
        reason: str | None = None
        if isinstance(resolved, _Resolved):
            try:
                return self._files_between(resolved, against)
            except (DiffUnavailable, GitLabIntegrationError) as exc:
                reason = scrub(getattr(exc, "message", None) or str(exc))
        else:
            reason = resolved
        return self._stored_files(workflow_id, iteration, against, reason)

    def _stored_files(
        self, workflow_id: uuid.UUID, iteration: int, against: str, reason: str | None
    ) -> FilesResult:
        if self._stored is None:
            raise DiffUnavailable(f"{reason}; no stored diff is available")
        if against != BASE:
            raise DiffUnavailable(
                f"{reason}; comparing with the previous iteration needs the local copy"
            )
        stored = self._stored.files(workflow_id, iteration)
        if stored is None:
            raise DiffUnavailable(f"{reason}; the stored run has no changed files")
        note = f"Showing the stored diff: {reason}." if reason else stored.note
        return FilesResult(stored.files, "stored", against, note, None, stored.newer_sha)

    def patch(self, workflow_id: uuid.UUID, iteration: int, against: str, path: str) -> PatchResult:
        resolved = self._resolve_iteration(workflow_id, iteration, against)
        reason: str | None = None
        if isinstance(resolved, _Resolved):
            try:
                files = self._files_between(resolved, against).files
                return self._patch_between(resolved, files, path)
            except (DiffUnavailable, GitLabIntegrationError) as exc:
                reason = scrub(getattr(exc, "message", None) or str(exc))
        else:
            reason = resolved
        if self._stored is not None and against == BASE:
            try:
                stored = self._stored.patch(workflow_id, iteration, path)
            except DiffUnavailable as exc:
                raise DiffUnavailable(f"{reason}; {exc}") from exc
            if stored is not None:
                note = f"Showing the stored diff: {reason}." if reason else stored.note
                return PatchResult(stored.patch, stored.truncated, "stored", note)
        raise DiffUnavailable(f"The diff of this file is not available: {reason}.")

    def compare_files(self, version_id: uuid.UUID, other_id: uuid.UUID) -> FilesResult:
        resolved = self._resolve_versions(version_id, other_id)
        try:
            return self._files_between(resolved, "versions")
        except GitLabIntegrationError as exc:
            raise DiffUnavailable(scrub(exc.message)) from exc

    def compare_patch(self, version_id: uuid.UUID, other_id: uuid.UUID, path: str) -> PatchResult:
        resolved = self._resolve_versions(version_id, other_id)
        try:
            files = self._files_between(resolved, "versions").files
            return self._patch_between(resolved, files, path)
        except GitLabIntegrationError as exc:
            raise DiffUnavailable(scrub(exc.message)) from exc
