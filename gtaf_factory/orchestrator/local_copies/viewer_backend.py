"""The review viewer's backend: the read model, the diff provider and the side-by-side rows, joined.

``LocalCopyViewerBackend`` implements ``gtaf_factory.factory_common.review_viewer.backend.ViewerBackend``. It
opens a database session per call (the server answers on its own threads), reads only, and turns
every "cannot show that" into ``NotFound`` or ``BadRequest`` with a message that is safe to show.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import LocalCopy, LocalCopyVersion
from gtaf_factory.factory_common.redaction import scrub, scrub_obj
from gtaf_factory.factory_common.review_viewer.backend import BadRequest, NotFound
from gtaf_factory.factory_common.review_viewer.sidebyside import build_rows, page
from gtaf_factory.orchestrator.local_copies.diffs import (
    AGAINST,
    DiffUnavailable,
    FilesResult,
    LocalCopyDiffs,
    PatchResult,
)
from gtaf_factory.orchestrator.local_copies.layout import CopyLayout
from gtaf_factory.orchestrator.local_copies.readmodel import fingerprint, workflow_summary
from gtaf_factory.orchestrator.local_copies.shots.store import read_manifest
from gtaf_factory.orchestrator.local_copies.shots.store import shot_file as read_shot_file

MAX_PATH_CHARS = 1024


class LocalCopyViewerBackend:
    def __init__(
        self,
        session: Callable[[], AbstractContextManager[Session]],
        diffs: LocalCopyDiffs,
        *,
        host: str,
        app_status: Callable[[uuid.UUID], dict[str, Any] | None] | None = None,
    ) -> None:
        self._session = session
        self._diffs = diffs
        self._host = host
        self._app_status = app_status

    def _app(self, workflow_id: uuid.UUID) -> dict[str, Any] | None:
        """The running app of the workflow (state, url, reason), or None. Never raises."""
        if self._app_status is None:
            return None
        try:
            status = self._app_status(workflow_id)
        except Exception:  # noqa: BLE001 - the panel must not break the page
            return None
        if status is None:
            return None
        cleaned: dict[str, Any] = scrub_obj({k: status.get(k) for k in ("state", "url", "reason")})
        return cleaned

    # ----- the workflow -----------------------------------------------------------------------

    def workflow(self, workflow_id: uuid.UUID) -> dict[str, Any]:
        with self._session() as db:
            summary = workflow_summary(db, workflow_id, self._host)
        app = self._app(workflow_id)
        summary["app"] = app
        summary["etag"] = self._with_app(summary["etag"], app)
        return summary

    @staticmethod
    def _with_app(etag: str, app: dict[str, Any] | None) -> str:
        """The etag also changes when the app's state does (the page polls it)."""
        if app is None:
            return etag
        return f"{etag}:{app.get('state')}:{app.get('url')}:{len(str(app.get('reason') or ''))}"

    def etag(self, workflow_id: uuid.UUID) -> str:
        with self._session() as db:
            base = fingerprint(db, workflow_id)
        return self._with_app(base, self._app(workflow_id))

    # ----- one iteration ----------------------------------------------------------------------

    @staticmethod
    def _check(iteration: int, against: str) -> None:
        if against not in AGAINST:
            raise BadRequest("against must be 'base' or 'previous'")
        if iteration < 1 or iteration > 1000:
            raise BadRequest("iteration must be a positive number")

    @staticmethod
    def _files_payload(result: FilesResult) -> dict[str, Any]:
        payload = {
            "files": [asdict(f) for f in result.files],
            "source": result.source,
            "against": result.against,
            "note": result.note,
            "older_sha": result.older_sha,
            "newer_sha": result.newer_sha,
        }
        cleaned: dict[str, Any] = scrub_obj(payload)
        return cleaned

    def files(self, workflow_id: uuid.UUID, iteration: int, against: str) -> dict[str, Any]:
        self._check(iteration, against)
        try:
            return self._files_payload(self._diffs.files(workflow_id, iteration, against))
        except DiffUnavailable as exc:
            raise NotFound(scrub(str(exc))) from exc

    @staticmethod
    def _diff_payload(result: PatchResult, path: str, offset: int, limit: int) -> dict[str, Any]:
        rows = build_rows(result.patch)
        payload = {
            "path": path,
            "source": result.source,
            "note": result.note,
            "truncated": result.truncated,
            **page(rows, offset, limit),
        }
        cleaned: dict[str, Any] = scrub_obj(payload)
        return cleaned

    @staticmethod
    def _check_path(path: str) -> None:
        if not path or len(path) > MAX_PATH_CHARS or "\x00" in path:
            raise BadRequest("path is required")

    def file_diff(
        self,
        workflow_id: uuid.UUID,
        iteration: int,
        against: str,
        path: str,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        self._check(iteration, against)
        self._check_path(path)
        try:
            result = self._diffs.patch(workflow_id, iteration, against, path)
        except DiffUnavailable as exc:
            raise NotFound(scrub(str(exc))) from exc
        return self._diff_payload(result, path, offset, limit)

    # ----- screenshots ------------------------------------------------------------------------

    def _version_layout(
        self, db: Session, version: LocalCopyVersion | None
    ) -> tuple[LocalCopyVersion, CopyLayout]:
        if version is None:
            raise NotFound("no local version for this workflow")
        copy = db.get(LocalCopy, version.copy_id)
        if copy is None or copy.host != self._host:
            raise NotFound("the local copy is not on this machine")
        return version, CopyLayout(self._diffs.root, copy.folder)

    def _shots_payload(
        self, version: LocalCopyVersion, layout: CopyLayout, iteration: int
    ) -> dict[str, Any]:
        manifest = read_manifest(layout, version.workflow_id, iteration)
        record = next(
            (i.get("shots") for i in version.iterations or [] if int(i["iteration"]) == iteration),
            None,
        )
        payload: dict[str, Any]
        if manifest is not None:
            payload = manifest.model_dump(mode="json")
        else:
            record = record if isinstance(record, dict) else {}
            payload = {
                "status": record.get("status", "pending"),
                "reason": record.get("reason"),
                "entries": [],
                "not_captured": [],
                "removed_pages": [],
                "descriptions": [],
                "description_note": None,
            }
        payload["iteration"] = iteration
        payload["version_id"] = str(version.version_id)
        cleaned: dict[str, Any] = scrub_obj(payload)
        return cleaned

    def shots(self, workflow_id: uuid.UUID, iteration: int) -> dict[str, Any]:
        if iteration < 1 or iteration > 1000:
            raise BadRequest("iteration must be a positive number")
        with self._session() as db:
            version, layout = self._version_layout(
                db,
                db.scalars(
                    select(LocalCopyVersion).where(LocalCopyVersion.workflow_id == workflow_id)
                ).first(),
            )
            return self._shots_payload(version, layout, iteration)

    def compare_shots(self, version_id: uuid.UUID, other_id: uuid.UUID) -> dict[str, Any]:
        sides: dict[str, Any] = {}
        with self._session() as db:
            for name, vid in (("older", version_id), ("newer", other_id)):
                version, layout = self._version_layout(db, db.get(LocalCopyVersion, vid))
                if not version.iterations:
                    raise NotFound("the version has no iteration")
                last = int(version.iterations[-1]["iteration"])
                sides[name] = {
                    "story": f"{version.story_id} {version.story_title}".strip(),
                    **self._shots_payload(version, layout, last),
                }
        return sides

    def shot_file(self, version_id: uuid.UUID, iteration: int, name: str) -> bytes:
        with self._session() as db:
            version, layout = self._version_layout(db, db.get(LocalCopyVersion, version_id))
            data = read_shot_file(layout, version.workflow_id, iteration, name)
        if data is None:
            raise NotFound("no such screenshot")
        return data

    # ----- two versions -----------------------------------------------------------------------

    def compare_files(self, version_id: uuid.UUID, other_id: uuid.UUID) -> dict[str, Any]:
        try:
            return self._files_payload(self._diffs.compare_files(version_id, other_id))
        except DiffUnavailable as exc:
            raise NotFound(scrub(str(exc))) from exc

    def compare_diff(
        self, version_id: uuid.UUID, other_id: uuid.UUID, path: str, offset: int, limit: int
    ) -> dict[str, Any]:
        self._check_path(path)
        try:
            result = self._diffs.compare_patch(version_id, other_id, path)
        except DiffUnavailable as exc:
            raise NotFound(scrub(str(exc))) from exc
        return self._diff_payload(result, path, offset, limit)
