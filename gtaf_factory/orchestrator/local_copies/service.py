"""``LocalCopyService``: everything a local copy does, with no terminal code.

* ``prepare`` / ``sync_iteration`` run inside a workflow's delivery half. They **never raise**: a
  failure comes back as an outcome with a one-line reason and the workflow carries on exactly as it
  would without the feature (LC-07, NFR-LC-4).
* The menu actions (update, check out, delete, ...) raise the typed errors of
  ``gtaf_factory.orchestrator.local_copies.models`` which the screens turn into messages.

Git goes through ``GitLabService`` only, so the read token never leaves that module and every local
operation is an action the policy engine allows (``update_local_copy``). The database is written
through a session of its own per operation, never the one the delivery graph is working in, so a
problem here cannot leave that session unusable.

Locking: the OS lock on ``<copy>/.lock`` is held from ``prepare`` until ``close`` and guards the
checked-out working tree. Versions are git refs, so deciding or deleting a version needs no lock.
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import (
    AuditActorType,
    AuditEventType,
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
)
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.factory_common.redaction import get_logger, scrub
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.audit.service import AuditService
from gtaf_factory.orchestrator.local_copies.layout import (
    CopyLayout,
    UnsafePathError,
    confined_rmtree,
    confined_unlink,
    copy_folder_name,
    dir_size,
    format_size,
)
from gtaf_factory.orchestrator.local_copies.lock import CopyBusyError, CopyLock, read_holder
from gtaf_factory.orchestrator.local_copies.models import (
    CleanupReport,
    CopyIdentity,
    CopyInfo,
    LocalCopyConfig,
    LocalCopyError,
    LocalCopyNotFoundError,
    LocalCopyUnavailableError,
    LocalEditsError,
    PrepareOutcome,
    PrepareStatus,
    SyncOutcome,
    SyncStatus,
    VersionInfo,
    VersionNotFoundError,
)
from gtaf_factory.orchestrator.local_copies.shots.store import prune_cache, read_manifest

if TYPE_CHECKING:
    from gtaf_factory.integrations.gitlab.service import GitLabService

logger = get_logger(__name__)

SessionFactory = Callable[[], AbstractContextManager[Session]]
#: Builds the ``GitLabService`` of the repository a copy belongs to (``None``: the ``.env`` one).
GitLabProvider = Callable[[uuid.UUID | None], "GitLabService"]

MAX_PATCH_BYTES = 5_000_000
_LIVE_VERSION = (LocalVersionStatus.IN_PROGRESS, LocalVersionStatus.SAVED)
_SHA_LEN = 40


def _now() -> datetime:
    return datetime.now(UTC)


def _reason(exc: BaseException) -> str:
    """One redacted line about why something failed."""
    if isinstance(exc, GitLabIntegrationError):
        return scrub(exc.message)[:300]
    if isinstance(exc, (LocalCopyError, CopyBusyError, UnsafePathError)):
        return scrub(str(exc))[:300]
    return f"{type(exc).__name__}: {scrub(str(exc))[:200]}"


def ref_for(workflow_id: uuid.UUID | str, name: str) -> str:
    return f"refs/factory/{workflow_id}/{name}"


def _is_sha(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == _SHA_LEN
        and all(c in "0123456789abcdef" for c in value)
    )


def _ref_present(repo: Path, ref: str) -> bool:
    """Is ``ref`` in the repository, as a loose ref file or in ``packed-refs``? (No git process:
    reading the folder is enough to tell a copy whose refs are gone.)"""
    git_dir = repo / ".git"
    if (git_dir / ref).is_file():
        return True
    try:
        packed = (git_dir / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(line.rstrip().endswith(f" {ref}") for line in packed.splitlines())


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


@dataclass
class _Held:
    """A copy this service holds the lock of, for one workflow."""

    copy_id: uuid.UUID
    layout: CopyLayout
    lock: CopyLock
    skip_sync: bool = False


class LocalCopyService:
    def __init__(
        self,
        session: SessionFactory,
        config: LocalCopyConfig,
        *,
        host: str | None = None,
        gitlab_for: GitLabProvider | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._session = session
        self._config = config
        self._host = host or socket.gethostname()
        self._gitlab_for = gitlab_for
        self._clock = clock
        self._held: dict[uuid.UUID, _Held] = {}

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def root(self) -> Path:
        return self._config.root

    # ----- plumbing ---------------------------------------------------------------------------

    def _layout(self, folder: str) -> CopyLayout:
        return CopyLayout(self._config.root, folder)

    def _gitlab(
        self, connection_id: uuid.UUID | None, given: GitLabService | None
    ) -> GitLabService:
        if given is not None:
            return given
        if self._gitlab_for is None:
            raise LocalCopyUnavailableError("git is not available for local copies in this session")
        try:
            return self._gitlab_for(connection_id)
        except LocalCopyError:
            raise
        except Exception as exc:  # noqa: BLE001 - missing credentials, a broken .env, ...
            raise LocalCopyUnavailableError(
                f"the repository's settings or credentials are not available ({_reason(exc)})"
            ) from exc

    def _audit(
        self,
        db: Session,
        workflow_id: uuid.UUID,
        event: AuditEventType,
        *,
        actor: str | None = None,
        **metadata: Any,
    ) -> None:
        AuditService(db).record(
            workflow_id,
            event,
            AuditActorType.HUMAN if actor else AuditActorType.SYSTEM,
            actor,
            metadata,
        )

    @staticmethod
    def _version_info(row: LocalCopyVersion) -> VersionInfo:
        return VersionInfo(
            version_id=row.version_id,
            copy_id=row.copy_id,
            workflow_id=row.workflow_id,
            status=row.status.value,
            story_id=row.story_id,
            story_title=row.story_title,
            branch=row.branch,
            baseline_sha=row.baseline_sha,
            final_sha=row.final_sha,
            iterations=[dict(i) for i in row.iterations or []],
            final_state=row.final_state,
            mr_url=row.mr_url,
            created_at=row.created_at,
            decided_at=row.decided_at,
            decided_by=row.decided_by,
        )

    def _copy_info(
        self, row: LocalCopy, *, size: bool = False, versions: list[LocalCopyVersion] | None = None
    ) -> CopyInfo:
        layout = self._layout(row.folder)
        live = [v for v in versions or [] if v.status in _LIVE_VERSION]
        return CopyInfo(
            copy_id=row.copy_id,
            host=row.host,
            repo_connection_id=row.repo_connection_id,
            gitlab_url=row.gitlab_url,
            project_path=row.project_path,
            base_branch=row.base_branch,
            folder=row.folder,
            path=layout.path,
            status=row.status.value,
            base_commit_sha=row.base_commit_sha,
            created_at=row.created_at,
            last_used_at=row.last_used_at,
            size_bytes=dir_size(layout.path) if size and layout.path.exists() else None,
            saved_versions=sum(1 for v in live if v.status is LocalVersionStatus.SAVED),
            in_progress_versions=sum(1 for v in live if v.status is LocalVersionStatus.IN_PROGRESS),
            busy_by=self._busy_by(row.copy_id, layout),
        )

    def _busy_by(self, copy_id: uuid.UUID, layout: CopyLayout) -> dict[str, Any] | None:
        if not layout.lock_file.exists():
            return None
        if any(h.copy_id == copy_id for h in self._held.values()):
            return read_holder(layout.lock_file) or {"pid": os.getpid()}
        probe = CopyLock(layout.lock_file)
        try:
            probe.acquire()
        except CopyBusyError as busy:
            return busy.holder or {"unknown": True}
        probe.release()
        return None

    # ----- a workflow's delivery half (fail open) ---------------------------------------------

    def prepare(
        self, workflow_id: uuid.UUID, identity: CopyIdentity, gitlab: GitLabService
    ) -> PrepareOutcome:
        """Find or create the copy for ``identity``, lock it, and bring it to the base branch head.

        Never raises. ``NEEDS_DECISION``: the person edited files; the lock stays held until
        ``keep_edits`` or ``discard_edits_and_refresh`` is called. Every outcome but ``READY`` and
        ``NEEDS_DECISION`` holds no lock.
        """
        if not self._config.enabled:
            return PrepareOutcome(PrepareStatus.DISABLED)
        try:
            return self._prepare(workflow_id, identity, gitlab)
        except CopyBusyError as busy:
            self._drop_held(workflow_id)
            return PrepareOutcome(PrepareStatus.BUSY, reason=str(busy), holder=busy.holder)
        except Exception as exc:  # noqa: BLE001 - fail open: reported, never raised
            logger.warning("local copy: prepare failed: %s", _reason(exc))
            self._drop_held(workflow_id)
            return PrepareOutcome(PrepareStatus.FAILED, reason=_reason(exc))

    def _prepare(
        self, workflow_id: uuid.UUID, identity: CopyIdentity, gitlab: GitLabService
    ) -> PrepareOutcome:
        folder = copy_folder_name(identity.gitlab_url, identity.project_path, identity.base_branch)
        layout = self._layout(folder)
        self._refuse_if_quarantined(layout)
        with self._session() as db:
            copy = self._find_or_create(db, identity, folder)
            copy_id = copy.copy_id
            db.commit()
        layout.ensure()
        lock = CopyLock(layout.lock_file)
        lock.acquire({"workflow_id": str(workflow_id), "host": self._host})
        self._held[workflow_id] = _Held(copy_id, layout, lock)
        ws = layout.workspace(str(workflow_id))

        created = False
        if (layout.repo / ".git").exists():
            changes = gitlab.working_tree_changes(ws)
            if changes.modified:
                return PrepareOutcome(
                    PrepareStatus.NEEDS_DECISION,
                    reason="the local copy has edited files",
                    copy_id=copy_id,
                    path=layout.path,
                    edited_files=changes.modified,
                )
            head = gitlab.refresh_local_copy(ws).head_sha
        else:
            if layout.repo.exists() and any(layout.repo.iterdir()):
                raise LocalCopyError(f"{layout.repo} exists but is not a clone")
            clone = gitlab.clone_repository(ws)
            head = gitlab.checkout_detached(ws, clone.base_commit_sha)
            created = True
        return self._ready(copy_id, layout, head, created)

    def _ready(
        self, copy_id: uuid.UUID, layout: CopyLayout, head: str, created: bool
    ) -> PrepareOutcome:
        with self._session() as db:
            copy = db.get(LocalCopy, copy_id)
            if copy is not None:
                copy.status = LocalCopyStatus.ACTIVE
                copy.deleted_at = None
                copy.base_commit_sha = head
                copy.last_used_at = self._clock()
                db.commit()
        warnings: list[str] = []
        limit = self._config.soft_limit_bytes
        if limit > 0:
            size = dir_size(layout.path)
            if size > limit:
                warnings.append(
                    f"the local copy takes {format_size(size)}, over the {format_size(limit)} "
                    "limit (LOCAL_COPY_SOFT_LIMIT_GB)"
                )
        return PrepareOutcome(
            PrepareStatus.READY,
            copy_id=copy_id,
            path=layout.path,
            created=created,
            head_sha=head,
            warnings=warnings,
        )

    def _find_or_create(self, db: Session, identity: CopyIdentity, folder: str) -> LocalCopy:
        row = db.scalars(
            select(LocalCopy).where(
                LocalCopy.host == self._host,
                LocalCopy.gitlab_url == identity.gitlab_url,
                LocalCopy.project_path == identity.project_path,
                LocalCopy.base_branch == identity.base_branch,
            )
        ).first()
        if row is None:
            row = LocalCopy(
                host=self._host,
                repo_connection_id=identity.repo_connection_id,
                gitlab_url=identity.gitlab_url,
                project_path=identity.project_path,
                base_branch=identity.base_branch,
                folder=folder,
                status=LocalCopyStatus.ACTIVE,
            )
            db.add(row)
            db.flush()
        elif identity.repo_connection_id is not None:
            row.repo_connection_id = identity.repo_connection_id
        return row

    def keep_edits(self, workflow_id: uuid.UUID) -> None:
        """The person chose to keep their edits: this run does not sync into the copy."""
        held = self._held.get(workflow_id)
        if held is not None:
            held.skip_sync = True

    def discard_edits_and_refresh(
        self, workflow_id: uuid.UUID, gitlab: GitLabService
    ) -> PrepareOutcome:
        """The person chose to discard their edits (tracked files and untracked ones in the copy),
        then the copy is brought to the base branch head. Never raises."""
        held = self._held.get(workflow_id)
        if held is None:
            return PrepareOutcome(PrepareStatus.FAILED, reason="no local copy is held")
        try:
            ws = held.layout.workspace(str(workflow_id))
            left = gitlab.reset_working_tree(ws)
            self._remove_untracked(held.layout, left.untracked)
            head = gitlab.refresh_local_copy(ws).head_sha
            return self._ready(held.copy_id, held.layout, head, False)
        except Exception as exc:  # noqa: BLE001 - fail open
            logger.warning("local copy: discarding edits failed: %s", _reason(exc))
            self._drop_held(workflow_id)
            return PrepareOutcome(PrepareStatus.FAILED, reason=_reason(exc))

    @staticmethod
    def _remove_untracked(layout: CopyLayout, paths: list[str]) -> None:
        for rel in paths:
            parts = [p for p in rel.replace("\\", "/").split("/") if p]
            if not parts or ".." in parts or parts[0].casefold() == ".git":
                continue
            target = layout.repo.joinpath(*parts)
            if rel.endswith("/"):
                confined_rmtree(target, layout.repo)
            else:
                confined_unlink(target, layout.repo)

    def _drop_held(self, workflow_id: uuid.UUID) -> None:
        held = self._held.pop(workflow_id, None)
        if held is not None:
            held.lock.release()

    def close(self, workflow_id: uuid.UUID | None = None) -> None:
        """Release the lock(s) this service holds (one workflow's, or all)."""
        for wf in [workflow_id] if workflow_id is not None else list(self._held):
            self._drop_held(wf)

    def sync_iteration(
        self, workflow_id: uuid.UUID, run: dict[str, Any], gitlab: GitLabService
    ) -> SyncOutcome:
        """Fetch an engineering run's pushed commit into the workflow's copy and check it out.

        ``run``: the stored engineering run (``iteration``, ``branch``, ``commit_sha``,
        ``base_sha_before``, ``pushed``). The commit GitLab serves must be the run's recorded
        one, or nothing is recorded. Never raises.
        """
        held = self._held.get(workflow_id)
        if held is None:
            return SyncOutcome(SyncStatus.SKIPPED, reason="no local copy is prepared for this run")
        if held.skip_sync:
            return SyncOutcome(SyncStatus.SKIPPED, reason="your edits were kept; not synced")
        try:
            return self._sync(workflow_id, held, run, gitlab)
        except Exception as exc:  # noqa: BLE001 - fail open: reported, never raised
            logger.warning("local copy: sync failed: %s", _reason(exc))
            return SyncOutcome(SyncStatus.FAILED, reason=_reason(exc))

    def _sync(
        self, workflow_id: uuid.UUID, held: _Held, run: dict[str, Any], gitlab: GitLabService
    ) -> SyncOutcome:
        iteration = run.get("iteration")
        branch, sha = run.get("branch"), run.get("commit_sha")
        if not isinstance(iteration, int) or isinstance(iteration, bool) or iteration < 1:
            return SyncOutcome(SyncStatus.SKIPPED, reason="the run has no iteration number")
        if not run.get("pushed") or not isinstance(branch, str) or not _is_sha(sha):
            return SyncOutcome(
                SyncStatus.SKIPPED, iteration=iteration, reason="the run did not push a commit"
            )
        assert isinstance(sha, str)
        wf = str(workflow_id)
        ws = held.layout.workspace(wf)
        ref = ref_for(wf, f"iter-{iteration}")
        gitlab.fetch_run_commit(ws, branch, ref, sha)

        base_ref = ref_for(wf, "base")
        baseline = run.get("base_sha_before")
        with self._session() as db:
            version = self._upsert_version(db, workflow_id, held.copy_id, run, branch)
            have_baseline = version.baseline_sha is not None
            db.commit()
        note = None
        if not have_baseline and _is_sha(baseline):
            if gitlab.commit_exists(ws, str(baseline)):
                gitlab.set_local_ref(ws, base_ref, str(baseline))
            else:
                baseline = None
                note = "the baseline commit is not in the local copy (shallow clone?)"
        elif not have_baseline:
            baseline = None

        changes = gitlab.working_tree_changes(ws)
        checked_out = False
        if not changes.modified:
            gitlab.checkout_detached(ws, sha)
            checked_out = True
        elif note is None:
            note = "your edits are in the copy, so its checked-out commit was left as it is"

        with self._session() as db:
            version = db.scalars(
                select(LocalCopyVersion)
                .where(LocalCopyVersion.workflow_id == workflow_id)
                .with_for_update()
            ).one()
            if not have_baseline and _is_sha(baseline):
                version.baseline_sha = str(baseline)
            entry = {
                "iteration": iteration,
                "commit_sha": sha,
                "ref": ref,
                "run_id": run.get("run_id"),
                "synced_at": self._clock().isoformat(),
            }
            kept = [i for i in version.iterations or [] if i.get("iteration") != iteration]
            version.iterations = sorted([*kept, entry], key=lambda i: int(i["iteration"]))
            version.final_sha = sha
            version.final_state = None
            copy = db.get(LocalCopy, held.copy_id)
            if copy is not None:
                copy.last_used_at = self._clock()
            self._audit(
                db,
                workflow_id,
                AuditEventType.LOCAL_COPY_SYNCED,
                version_id=str(version.version_id),
                iteration=iteration,
                commit_sha=sha,
                checked_out=checked_out,
                folder=held.layout.folder,
            )
            db.flush()
            self._write_version_file(held.layout, version)
            db.commit()
            version_id = version.version_id
        return SyncOutcome(
            SyncStatus.SYNCED,
            reason=note,
            iteration=iteration,
            commit_sha=sha,
            version_id=version_id,
            checked_out=checked_out,
            path=held.layout.path,
        )

    def _prune_shot_cache(self, db: Session, copy: LocalCopy) -> None:
        """Drop cached "before" screenshots no live version of the copy has as its baseline."""
        keep = {
            v.baseline_sha
            for v in db.scalars(
                select(LocalCopyVersion).where(
                    LocalCopyVersion.copy_id == copy.copy_id,
                    LocalCopyVersion.status.in_(
                        [LocalVersionStatus.IN_PROGRESS, LocalVersionStatus.SAVED]
                    ),
                )
            )
            if v.baseline_sha
        }
        try:
            prune_cache(self._layout(copy.folder), keep)
        except Exception as exc:  # noqa: BLE001 - tidying must not fail a delete
            logger.warning("local copy: could not prune the screenshot cache: %s", _reason(exc))

    def record_shots(self, workflow_id: uuid.UUID, iteration: int, shots: dict[str, Any]) -> None:
        """Record what the screenshot capture of an iteration came to (``status``, ``reason``,
        ``routes``, ``captured``) with the version. Called from the background worker, so the
        row is locked while the iteration list is rewritten."""
        with self._session() as db:
            version = db.scalars(
                select(LocalCopyVersion)
                .where(LocalCopyVersion.workflow_id == workflow_id)
                .with_for_update()
            ).first()
            if version is None:
                return
            iterations = [dict(i) for i in version.iterations or []]
            for item in iterations:
                if int(item.get("iteration", 0)) == iteration:
                    item["shots"] = shots
            version.iterations = iterations
            copy = db.get(LocalCopy, version.copy_id)
            db.flush()
            if copy is not None and (self._layout(copy.folder).repo / ".git").is_dir():
                self._write_version_file(self._layout(copy.folder), version)
            db.commit()

    def _upsert_version(
        self,
        db: Session,
        workflow_id: uuid.UUID,
        copy_id: uuid.UUID,
        run: dict[str, Any],
        branch: str,
    ) -> LocalCopyVersion:
        row = db.scalars(
            select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
        ).first()
        story_id = str(run.get("story_id") or "")[:32] or "unknown"
        if row is None:
            row = LocalCopyVersion(
                copy_id=copy_id,
                workflow_id=workflow_id,
                story_id=story_id,
                story_title=self._story_title(db, workflow_id),
                branch=branch,
            )
            db.add(row)
        else:
            if row.copy_id != copy_id:  # the workflow moved to another copy: start over there
                row.copy_id = copy_id
                row.iterations = []
                row.baseline_sha = None
            row.branch = branch
            row.story_id = story_id
        # A resumed workflow (or one decided earlier) is in progress again.
        row.status = LocalVersionStatus.IN_PROGRESS
        row.decided_at = None
        row.decided_by = None
        db.flush()
        return row

    @staticmethod
    def _latest_content(db: Session, workflow_id: uuid.UUID, kind: ArtefactType) -> dict[str, Any]:
        service = ArtefactService(db)
        for ref in service.get_for_workflow(workflow_id):
            if ref.type is kind:
                content = service.get_latest_version(ref.artefact_id).content
                return content if isinstance(content, dict) else {}
        return {}

    def _story_title(self, db: Session, workflow_id: uuid.UUID) -> str:
        title = self._latest_content(db, workflow_id, ArtefactType.USER_STORY).get("title")
        return str(title or "")[:255]

    def _write_version_file(self, layout: CopyLayout, row: LocalCopyVersion) -> None:
        info = self._version_info(row)
        record = {
            "version_id": str(info.version_id),
            "workflow_id": str(info.workflow_id),
            "status": info.status,
            "story_id": info.story_id,
            "story_title": info.story_title,
            "branch": info.branch,
            "baseline_sha": info.baseline_sha,
            "final_sha": info.final_sha,
            "iterations": info.iterations,
            "final_state": info.final_state,
            "mr_url": info.mr_url,
            "created_at": info.created_at.isoformat() if info.created_at else None,
            "decided_at": info.decided_at.isoformat() if info.decided_at else None,
            "decided_by": info.decided_by,
        }
        _atomic_write(
            layout.version_dir(str(info.workflow_id)) / "version.json",
            json.dumps(record, indent=2, sort_keys=True, default=str) + "\n",
        )

    # ----- the end of a workflow --------------------------------------------------------------

    def pending_decision(self, workflow_id: uuid.UUID) -> VersionInfo | None:
        """The workflow's version when it still waits for *save* or *discard* (LC-50)."""
        with self._session() as db:
            row = db.scalars(
                select(LocalCopyVersion).where(
                    LocalCopyVersion.workflow_id == workflow_id,
                    LocalCopyVersion.status == LocalVersionStatus.IN_PROGRESS,
                )
            ).first()
            return self._version_info(row) if row is not None else None

    def decide_version(
        self,
        workflow_id: uuid.UUID,
        *,
        save: bool,
        actor: str,
        final_state: str | None = None,
        gitlab: GitLabService | None = None,
    ) -> VersionInfo:
        """Save the workflow's version (sets its ``final`` ref, writes ``changes.patch``) or
        discard it (removes its refs and files). Only local things change; the remote branch and
        the Draft MR are never touched (LC-53)."""
        with self._session() as db:
            row = db.scalars(
                select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
            ).first()
            if row is None:
                raise VersionNotFoundError("this workflow has no local version")
            if row.status is not LocalVersionStatus.IN_PROGRESS:
                raise LocalCopyError(f"the version is already {row.status.value.lower()}")
            copy = db.get(LocalCopy, row.copy_id)
            if copy is None:
                raise LocalCopyNotFoundError("the version's local copy is gone")
            layout = self._layout(copy.folder)
            wf = str(workflow_id)
            ws = layout.workspace(wf)
            has_repo = (layout.repo / ".git").is_dir()
            if save and not has_repo:
                raise LocalCopyError(
                    "the local copy's folder is missing; the version cannot be saved"
                )
            git = self._gitlab(copy.repo_connection_id, gitlab) if has_repo else None
            if save:
                self._save(row, layout, git, ws, wf)
                row.status = LocalVersionStatus.SAVED
                event = AuditEventType.LOCAL_VERSION_SAVED
            else:
                if git is not None:
                    self._remove_refs(git, ws, row)
                confined_rmtree(layout.version_dir(wf), layout.path)
                row.status = LocalVersionStatus.DISCARDED
                db.flush()
                self._prune_shot_cache(db, copy)
                event = AuditEventType.LOCAL_VERSION_DISCARDED
            row.decided_at = self._clock()
            row.decided_by = actor
            row.final_state = final_state or row.final_state
            row.mr_url = self._mr_url(db, workflow_id) or row.mr_url
            self._audit(
                db,
                workflow_id,
                event,
                actor=actor,
                version_id=str(row.version_id),
                folder=copy.folder,
                final_sha=row.final_sha,
                iterations=len(row.iterations or []),
            )
            db.flush()
            if save:
                self._write_version_file(layout, row)
            db.commit()
            return self._version_info(row)

    def _mr_url(self, db: Session, workflow_id: uuid.UUID) -> str | None:
        url = self._latest_content(db, workflow_id, ArtefactType.MERGE_REQUEST).get("mr_url")
        return str(url)[:512] if isinstance(url, str) and url else None

    def _save(self, row: LocalCopyVersion, layout: CopyLayout, git: Any, ws: Any, wf: str) -> None:
        iterations = row.iterations or []
        if not iterations:
            raise LocalCopyError("the version has no iteration to save")
        final = str(iterations[-1]["commit_sha"])
        git.set_local_ref(ws, ref_for(wf, "final"), final)
        row.final_sha = final
        patch_path = layout.version_dir(wf) / "changes.patch"
        baseline = row.baseline_sha
        if baseline and git.commit_exists(ws, baseline):
            patch = git.diff_between(ws, baseline, final, MAX_PATCH_BYTES)
            _atomic_write(patch_path, patch)
        else:
            confined_unlink(patch_path, layout.path)

    @staticmethod
    def _remove_refs(git: Any, ws: Any, row: LocalCopyVersion) -> None:
        wf = str(row.workflow_id)
        names = ["base", "final", *[f"iter-{i['iteration']}" for i in row.iterations or []]]
        for name in names:
            git.remove_local_ref(ws, ref_for(wf, name))

    # ----- menu actions -----------------------------------------------------------------------

    @staticmethod
    def _refuse_if_quarantined(layout: CopyLayout) -> None:
        if layout.quarantine_file.exists():
            try:
                reason = layout.quarantine_file.read_text(encoding="utf-8")[:300].strip()
            except OSError:
                reason = ""
            raise LocalCopyError(
                "the local copy is quarantined"
                + (f" ({reason})" if reason else "")
                + "; delete it from the Local copies menu"
            )

    def quarantine_copy(self, folder: str, reason: str) -> None:
        """Mark a copy as quarantined: no host git operation touches it until it is deleted.
        Never raises (it runs while a session is being torn down)."""
        try:
            layout = self._layout(folder)
            layout.quarantine_file.write_text(reason[:500], encoding="utf-8")
            with self._session() as db:
                row = db.scalars(
                    select(LocalCopy).where(
                        LocalCopy.host == self._host, LocalCopy.folder == folder
                    )
                ).first()
                if row is not None:
                    row.status = LocalCopyStatus.QUARANTINED
                    db.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("local copy: could not record the quarantine: %s", _reason(exc))

    @contextmanager
    def _locked(self, copy: CopyInfo, action: str) -> Iterator[CopyLayout]:
        layout = self._layout(copy.folder)
        self._refuse_if_quarantined(layout)
        lock = CopyLock(layout.lock_file)
        lock.acquire({"action": action, "host": self._host})
        try:
            yield layout
        finally:
            lock.release()

    def _row(self, db: Session, copy_id: uuid.UUID) -> LocalCopy:
        row = db.get(LocalCopy, copy_id)
        if row is None or row.host != self._host:
            raise LocalCopyNotFoundError("no such local copy on this machine")
        return row

    def get_copy(self, copy_id: uuid.UUID) -> CopyInfo:
        with self._session() as db:
            row = self._row(db, copy_id)
            versions = list(
                db.scalars(select(LocalCopyVersion).where(LocalCopyVersion.copy_id == copy_id))
            )
            return self._copy_info(row, versions=versions)

    def list_copies(self, *, with_sizes: bool = False) -> list[CopyInfo]:
        """The copies of this machine that are not deleted, newest use first. Reconciles first."""
        self.reconcile()
        with self._session() as db:
            rows = list(
                db.scalars(
                    select(LocalCopy)
                    .where(
                        LocalCopy.host == self._host, LocalCopy.status != LocalCopyStatus.DELETED
                    )
                    .order_by(LocalCopy.last_used_at.desc())
                )
            )
            out = []
            for row in rows:
                versions = list(
                    db.scalars(
                        select(LocalCopyVersion).where(LocalCopyVersion.copy_id == row.copy_id)
                    )
                )
                out.append(self._copy_info(row, size=with_sizes, versions=versions))
            return out

    def list_versions(self, copy_id: uuid.UUID) -> list[VersionInfo]:
        """The versions of a copy that still exist (any status but ``DELETED``/``DISCARDED``)."""
        with self._session() as db:
            self._row(db, copy_id)
            rows = db.scalars(
                select(LocalCopyVersion)
                .where(
                    LocalCopyVersion.copy_id == copy_id,
                    LocalCopyVersion.status.in_(
                        [
                            LocalVersionStatus.IN_PROGRESS,
                            LocalVersionStatus.SAVED,
                            LocalVersionStatus.LOST,
                        ]
                    ),
                )
                .order_by(LocalCopyVersion.created_at.desc())
            )
            return [self._version_info(r) for r in rows]

    def get_version(self, version_id: uuid.UUID) -> VersionInfo:
        with self._session() as db:
            row = db.get(LocalCopyVersion, version_id)
            if row is None:
                raise VersionNotFoundError("no such version")
            return self._version_info(row)

    def reconcile(self) -> None:
        """Compare the records with the folders: a copy whose folder is gone is ``MISSING`` (and
        its versions ``LOST``); a version whose refs are gone is ``LOST``; a folder that came back
        makes its copy ``ACTIVE`` again. Never raises."""
        try:
            with self._session() as db:
                rows = db.scalars(
                    select(LocalCopy).where(
                        LocalCopy.host == self._host, LocalCopy.status != LocalCopyStatus.DELETED
                    )
                )
                for row in rows:
                    self._reconcile_copy(db, row)
                db.commit()
        except Exception as exc:  # noqa: BLE001 - listing must work even when this cannot
            logger.warning("local copy: reconcile failed: %s", _reason(exc))

    def _reconcile_copy(self, db: Session, row: LocalCopy) -> None:
        layout = self._layout(row.folder)
        versions = list(
            db.scalars(select(LocalCopyVersion).where(LocalCopyVersion.copy_id == row.copy_id))
        )
        if not (layout.repo / ".git").is_dir():
            row.status = LocalCopyStatus.MISSING
            for version in versions:
                if version.status in _LIVE_VERSION:
                    version.status = LocalVersionStatus.LOST
            return
        quarantined = layout.quarantine_file.exists()
        row.status = LocalCopyStatus.QUARANTINED if quarantined else LocalCopyStatus.ACTIVE
        for version in versions:
            if version.status not in _LIVE_VERSION:
                continue
            wf = str(version.workflow_id)
            last = (version.iterations or [{}])[-1].get("iteration")
            wanted = ref_for(
                wf, "final" if version.status is LocalVersionStatus.SAVED else f"iter-{last}"
            )
            if last is not None and not _ref_present(layout.repo, wanted):
                version.status = LocalVersionStatus.LOST
                continue
            self._reconcile_shots(layout, version)

    @staticmethod
    def _reconcile_shots(layout: CopyLayout, version: LocalCopyVersion) -> None:
        """An iteration whose screenshots are recorded as done but whose manifest is gone from the
        folder is marked failed, never silently dropped."""
        changed = False
        iterations = [dict(i) for i in version.iterations or []]
        for item in iterations:
            shots = item.get("shots")
            if not isinstance(shots, dict) or shots.get("status") != "done":
                continue
            if read_manifest(layout, version.workflow_id, int(item["iteration"])) is None:
                item["shots"] = {
                    **shots,
                    "status": "failed",
                    "reason": "the screenshots are missing from the folder",
                    "captured": 0,
                }
                changed = True
        if changed:
            version.iterations = iterations

    def refresh_copy(self, copy_id: uuid.UUID, *, gitlab: GitLabService | None = None) -> str:
        """*Update*: fetch the base branch and check it out. Refused while the copy is in use or
        holds edits. Returns the new head commit."""
        copy = self.get_copy(copy_id)
        git = self._gitlab(copy.repo_connection_id, gitlab)
        with self._locked(copy, "update") as layout:
            if not (layout.repo / ".git").exists():
                raise LocalCopyError("the local copy's folder is missing")
            ws = layout.workspace("update")
            changes = git.working_tree_changes(ws)
            if changes.modified:
                raise LocalEditsError(changes.modified)
            head = git.refresh_local_copy(ws).head_sha
        with self._session() as db:
            row = self._row(db, copy_id)
            row.base_commit_sha = head
            row.last_used_at = self._clock()
            db.commit()
        return head

    def checkout_version(
        self, version_id: uuid.UUID, *, gitlab: GitLabService | None = None
    ) -> str:
        """*Check out this version* into the copy's working tree (its final commit, detached).
        Refused while the copy is in use or holds edits."""
        version = self.get_version(version_id)
        copy = self.get_copy(version.copy_id)
        if version.status not in ("SAVED", "IN_PROGRESS"):
            raise LocalCopyError(
                f"the version is {version.status.lower()}; it cannot be checked out"
            )
        git = self._gitlab(copy.repo_connection_id, gitlab)
        wf = str(version.workflow_id)
        with self._locked(copy, "checkout") as layout:
            ws = layout.workspace(wf)
            changes = git.working_tree_changes(ws)
            if changes.modified:
                raise LocalEditsError(changes.modified)
            name = (
                "final"
                if version.status == "SAVED"
                else f"iter-{version.iterations[-1]['iteration']}"
            )
            sha = git.local_ref_sha(ws, ref_for(wf, name))
            if sha is None:
                self._mark_lost(version_id)
                raise LocalCopyError("this version's commits are no longer in the local copy")
            head = git.checkout_detached(ws, sha)
        with self._session() as db:
            row = self._row(db, copy.copy_id)
            row.last_used_at = self._clock()
            db.commit()
        return head

    def _mark_lost(self, version_id: uuid.UUID) -> None:
        with self._session() as db:
            row = db.get(LocalCopyVersion, version_id)
            if row is not None:
                row.status = LocalVersionStatus.LOST
                db.commit()

    def discard_local_edits(
        self, copy_id: uuid.UUID, *, gitlab: GitLabService | None = None
    ) -> list[str]:
        """Throw away a person's edits in the copy (tracked files and untracked ones). Returns the
        untracked paths removed."""
        copy = self.get_copy(copy_id)
        git = self._gitlab(copy.repo_connection_id, gitlab)
        with self._locked(copy, "discard edits") as layout:
            ws = layout.workspace("discard")
            left = git.reset_working_tree(ws)
            self._remove_untracked(layout, left.untracked)
            return left.untracked

    def delete_version(
        self, version_id: uuid.UUID, *, actor: str, gitlab: GitLabService | None = None
    ) -> VersionInfo:
        """Remove one version of a copy: its refs and files. The remote branch stays."""
        with self._session() as db:
            row = db.get(LocalCopyVersion, version_id)
            if row is None:
                raise VersionNotFoundError("no such version")
            copy = self._row(db, row.copy_id)
            layout = self._layout(copy.folder)
            wf = str(row.workflow_id)
            if (layout.repo / ".git").is_dir():
                git = self._gitlab(copy.repo_connection_id, gitlab)
                self._remove_refs(git, layout.workspace(wf), row)
            confined_rmtree(layout.version_dir(wf), layout.path)
            row.status = LocalVersionStatus.DELETED
            db.flush()
            self._prune_shot_cache(db, copy)
            self._audit(
                db,
                row.workflow_id,
                AuditEventType.LOCAL_VERSION_DELETED,
                actor=actor,
                version_id=str(row.version_id),
                folder=copy.folder,
            )
            db.commit()
            return self._version_info(row)

    def delete_copy(self, copy_id: uuid.UUID, *, actor: str) -> int:
        """Delete a local copy's folder and everything in it. Refused while it is in use. Every
        version it held is marked ``DELETED`` and audited against its workflow. Returns how many
        versions were removed. The remote branches and Draft MRs are untouched."""
        copy = self.get_copy(copy_id)
        layout = self._layout(copy.folder)
        lock = CopyLock(layout.lock_file)
        if layout.path.exists():
            lock.acquire({"action": "delete", "host": self._host})
        removed = 0
        try:
            with self._session() as db:
                row = self._row(db, copy_id)
                versions = list(
                    db.scalars(select(LocalCopyVersion).where(LocalCopyVersion.copy_id == copy_id))
                )
                if layout.path.exists():
                    self._empty_folder(layout)
                for version in versions:
                    if version.status in (*_LIVE_VERSION, LocalVersionStatus.LOST):
                        version.status = LocalVersionStatus.DELETED
                        removed += 1
                        self._audit(
                            db,
                            version.workflow_id,
                            AuditEventType.LOCAL_VERSION_DELETED,
                            actor=actor,
                            version_id=str(version.version_id),
                            folder=copy.folder,
                            reason="local copy deleted",
                        )
                row.status = LocalCopyStatus.DELETED
                row.deleted_at = self._clock()
                db.commit()
        finally:
            lock.release()
        # The lock file is the last thing in the folder: nothing can lock it any more.
        confined_unlink(layout.lock_file, layout.path)
        confined_rmtree(layout.path, self._config.root)
        logger.info("local copy deleted: %s (%d versions)", copy.folder, removed)
        return removed

    @staticmethod
    def _empty_folder(layout: CopyLayout) -> None:
        """Everything in the copy's folder except its lock file, which is held."""
        for child in sorted(layout.path.iterdir()):
            if child.name == layout.lock_file.name:
                continue
            if child.is_dir() and not child.is_symlink():
                confined_rmtree(child, layout.path)
            else:
                confined_unlink(child, layout.path)

    def cleanup(self) -> CleanupReport:
        """*Clean up*: forget copies whose folder is gone, remove leftovers of discarded versions,
        and report what is left."""
        self.reconcile()
        removed_missing = removed_leftovers = 0
        notes: list[str] = []
        with self._session() as db:
            for row in db.scalars(
                select(LocalCopy).where(
                    LocalCopy.host == self._host, LocalCopy.status == LocalCopyStatus.MISSING
                )
            ):
                row.status = LocalCopyStatus.DELETED
                row.deleted_at = self._clock()
                removed_missing += 1
            db.flush()
            discarded = db.execute(
                select(LocalCopyVersion, LocalCopy)
                .join(LocalCopy, LocalCopy.copy_id == LocalCopyVersion.copy_id)
                .where(
                    LocalCopy.host == self._host,
                    LocalCopyVersion.status.in_(
                        [LocalVersionStatus.DISCARDED, LocalVersionStatus.DELETED]
                    ),
                )
            ).all()
            for version, copy in discarded:
                layout = self._layout(copy.folder)
                leftover = layout.versions_dir / str(version.workflow_id)
                if leftover.exists():
                    try:
                        confined_rmtree(leftover, layout.path)
                        removed_leftovers += 1
                    except UnsafePathError as exc:
                        notes.append(str(exc))
            db.commit()
            total = sum(
                dir_size(self._layout(c.folder).path)
                for c in db.scalars(
                    select(LocalCopy).where(
                        LocalCopy.host == self._host, LocalCopy.status != LocalCopyStatus.DELETED
                    )
                )
            )
        return CleanupReport(removed_missing, removed_leftovers, total, notes)

    def total_size(self) -> int:
        return dir_size(self._config.root) if self._config.root.exists() else 0
