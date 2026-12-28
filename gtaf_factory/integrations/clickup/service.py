"""Keep one ClickUp task per workflow, in one list per repository, inside the root folder.

``ClickUpSync.sync`` is idempotent: it renders the workflow from the database and brings ClickUp to
match. Calling it twice, or after a crash half way, is safe. It writes only to ids stored in
``clickup_links`` (the client refuses anything else, see ``client.py``).

    root folder (CLICKUP_ROOT_FOLDER_ID)      "Automation"
      └─ list per repository                  "my-repo"           key: <host>/<project path>
           └─ task per workflow               "Add login [wf-1a2b3c4d]"
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from gtaf_factory.database.models.clickup_link import (
    KIND_FOLDER,
    KIND_LIST,
    KIND_TASK,
    ClickUpLink,
)
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.integrations.clickup.client import ClickUpClient, ClickUpError
from gtaf_factory.integrations.clickup.config import ClickUpSettings
from gtaf_factory.integrations.clickup.render import Snapshot, build_snapshot

logger = get_logger("factory.clickup")

STATUS_CACHE_SECONDS = 600.0
#: The list inside a repository's sub-folder that holds its workflow tasks.
WORKFLOWS_LIST = "Workflows"
#: The list next to it that full automation reads backlog tasks from.
BACKLOG_LIST = "Backlog"

CREATED = "created"
UPDATED = "updated"
UNCHANGED = "unchanged"
SKIPPED = "skipped"


@dataclass(frozen=True)
class _RepoOnly:
    """The part of a ``Snapshot`` that finding a repository's containers needs."""

    repo_key: str
    repo_name: str


@dataclass(frozen=True)
class SyncResult:
    outcome: str
    task_url: str | None = None


class ClickUpSync:
    def __init__(self, settings: ClickUpSettings, client: ClickUpClient) -> None:
        self._settings = settings
        self._client = client
        self._statuses: dict[str, tuple[float, list[str]]] = {}

    # ----- entry point ------------------------------------------------------------------------

    def sync(self, db: Session, workflow_id: uuid.UUID) -> SyncResult:
        """Bring the workflow's ClickUp task up to date; creates the list and task when missing.

        Takes a per-workflow lock in the database (held until the commit at the end) so two
        processes never create two tasks. Commits once, on success. On a ClickUp error the error is recorded on the link (if there is one)
        and re-raised for the caller to log.
        """
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"clickup:{workflow_id}"}
        )
        snapshot = build_snapshot(
            db, workflow_id, review_url_template=self._settings.clickup_review_url_template
        )
        if snapshot is None:
            db.rollback()
            return SyncResult(SKIPPED)
        if (
            snapshot.state is WorkflowState.NEW
            and db.get(ClickUpLink, (KIND_TASK, str(workflow_id))) is None
        ):
            # A workflow that was only created has not started: its card appears when the Product
            # Manager agent begins (the first move out of NEW), not before.
            db.rollback()
            return SyncResult(SKIPPED)
        try:
            result = self._push(db, snapshot)
        except ClickUpError as exc:
            db.rollback()
            self._remember_error(db, snapshot, str(exc))
            raise
        db.commit()
        return result

    # ----- the work ---------------------------------------------------------------------------

    def _push(self, db: Session, snap: Snapshot) -> SyncResult:
        for folder in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == KIND_FOLDER)):
            self._client.allow_folder(folder.clickup_id)
        task = db.get(ClickUpLink, (KIND_TASK, str(snap.workflow_id)))
        # A task stays in the list it was created in; only a new task goes to the repository's list.
        list_id = task.parent_id if task is not None and task.parent_id else None
        if list_id is None:
            list_id = self._ensure_list(db, snap).clickup_id
        self._client.allow_list(list_id)
        status = snap.status_for(self._list_statuses(list_id))
        fields = {"name": snap.task_name, "markdown_content": snap.description}
        if status:
            fields["status"] = status
        now = datetime.now(UTC)

        if task is not None:
            if task.content_hash == snap.content_hash and not task.last_error:
                return SyncResult(UNCHANGED, task.url)
            self._client.allow_task(task.clickup_id)
            try:
                self._client.update_task(task.clickup_id, fields)
            except ClickUpError as exc:
                if exc.status != 404:
                    raise
                # A person deleted the task in ClickUp: make a new one rather than fail forever.
                db.delete(task)
                db.flush()
                task = None
                list_id = self._ensure_list(db, snap).clickup_id
            else:
                task.content_hash = snap.content_hash
                task.last_synced_at = now
                task.last_error = None
                db.add(task)
                return SyncResult(UPDATED, task.url)

        created = self._client.create_task(list_id, fields)
        task_id = str(created.get("id") or "")
        if not task_id:
            raise ClickUpError("ClickUp did not return the new task's id")
        db.add(
            ClickUpLink(
                kind=KIND_TASK,
                key=str(snap.workflow_id),
                clickup_id=task_id,
                parent_id=list_id,
                name=snap.task_name[:255],
                url=created.get("url"),
                content_hash=snap.content_hash,
                last_synced_at=now,
            )
        )
        db.flush()
        return SyncResult(CREATED, created.get("url"))

    def _ensure_list(self, db: Session, snap: Snapshot) -> ClickUpLink:
        link = db.get(ClickUpLink, (KIND_LIST, snap.repo_key))
        if link is not None:
            if link.parent_id and link.parent_id != self._client.root_folder_id:
                self._client.allow_folder(link.parent_id)
            self._client.allow_list(link.clickup_id)
            return link
        if self._settings.clickup_repo_container == "folder":
            return self._ensure_list_in_folder(db, snap)
        taken = {
            row.clickup_id
            for row in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == KIND_LIST))
        }
        name = self._container_name(db, snap, KIND_LIST)
        adopted = next(
            (
                item
                for item in self._client.root_lists()
                if item["name"].strip().lower() == name.lower() and item["id"] not in taken
            ),
            None,
        )
        if adopted is not None:
            list_id, list_name, url = adopted["id"], adopted["name"], None
            self._client.allow_list(list_id)
        else:
            made = self._client.create_list(
                name,
                content=f"Workflows of the repository `{snap.repo_key}`, kept by the "
                "AI Agent Product Factory.",
            )
            list_id = str(made.get("id") or "")
            if not list_id:
                raise ClickUpError("ClickUp did not return the new list's id")
            list_name, url = name, None
        link = ClickUpLink(
            kind=KIND_LIST,
            key=snap.repo_key,
            clickup_id=list_id,
            parent_id=self._client.root_folder_id,
            name=list_name[:255],
            url=url,
            last_synced_at=datetime.now(UTC),
        )
        db.add(link)
        db.flush()
        return link

    def _ensure_list_in_folder(self, db: Session, snap: Snapshot) -> ClickUpLink:
        """Folder mode: ``<root>/<repo>/Workflows``; both parts are created or adopted once."""
        folder = db.get(ClickUpLink, (KIND_FOLDER, snap.repo_key))
        if folder is None:
            name = self._container_name(db, snap, KIND_FOLDER)
            taken = {
                row.clickup_id
                for row in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == KIND_FOLDER))
            }
            adopted = next(
                (
                    item
                    for item in self._client.root_folders()
                    if item["name"].strip().lower() == name.lower() and item["id"] not in taken
                ),
                None,
            )
            if adopted is not None:
                folder_id, folder_name = adopted["id"], adopted["name"]
                self._client.allow_folder(folder_id)
            else:
                made = self._client.create_repo_folder(name)
                folder_id = str(made.get("id") or "")
                if not folder_id:
                    raise ClickUpError("ClickUp did not return the new folder's id")
                folder_name = name
            folder = ClickUpLink(
                kind=KIND_FOLDER,
                key=snap.repo_key,
                clickup_id=folder_id,
                parent_id=self._client.root_folder_id,
                name=folder_name[:255],
                last_synced_at=datetime.now(UTC),
            )
            db.add(folder)
            db.flush()
        self._client.allow_folder(folder.clickup_id)
        existing = next(
            (
                item
                for item in self._client.folder_lists(folder.clickup_id)
                if item["name"].strip().lower() == WORKFLOWS_LIST.lower()
            ),
            None,
        )
        if existing is not None:
            list_id = existing["id"]
            self._client.allow_list(list_id)
        else:
            made = self._client.create_list(
                WORKFLOWS_LIST,
                content=f"Workflows of the repository `{snap.repo_key}`, kept by the "
                "AI Agent Product Factory.",
                folder_id=folder.clickup_id,
            )
            list_id = str(made.get("id") or "")
            if not list_id:
                raise ClickUpError("ClickUp did not return the new list's id")
        link = ClickUpLink(
            kind=KIND_LIST,
            key=snap.repo_key,
            clickup_id=list_id,
            parent_id=folder.clickup_id,
            name=WORKFLOWS_LIST,
            last_synced_at=datetime.now(UTC),
        )
        db.add(link)
        db.flush()
        return link

    def ensure_backlog_list(
        self, db: Session, repo_key: str, repo_name: str, *, create: bool = True
    ) -> dict[str, str | None]:
        """The repository's backlog list next to its workflow list: ``<repo>/Backlog`` in folder
        mode, ``<repo> Backlog`` in the root folder in list mode. Adopted when a list of that name
        is there, created when ``create``; ``{"id", "name", "url"}``. Does not commit."""
        snap = _RepoOnly(repo_key, repo_name)
        workflows = self._ensure_list(db, snap)  # type: ignore[arg-type]
        in_folder = bool(workflows.parent_id) and workflows.parent_id != self._client.root_folder_id
        if in_folder:
            name = BACKLOG_LIST
            existing = self._client.folder_lists(str(workflows.parent_id))
        else:
            name = f"{workflows.name or repo_name} {BACKLOG_LIST}"
            existing = self._client.root_lists()
        found = next(
            (item for item in existing if item["name"].strip().lower() == name.lower()), None
        )
        if found is not None:
            return {"id": found["id"], "name": found["name"], "url": None}
        if not create:
            raise ClickUpError(f"there is no list called {name!r} next to the workflow list")
        made = self._client.create_list(
            name,
            content=(
                f"Backlog of `{repo_key}` for the AI Agent Product Factory. Move a task to the "
                "status 'ready for ai' and, while full automation is on, the factory takes it, "
                "runs it and opens a Draft MR."
            ),
            folder_id=str(workflows.parent_id) if in_folder else None,
        )
        list_id = str(made.get("id") or "")
        if not list_id:
            raise ClickUpError("ClickUp did not return the new list's id")
        return {"id": list_id, "name": name, "url": made.get("url")}

    def _container_name(self, db: Session, snap: Snapshot, kind: str) -> str:
        """The repository's name; the full path when another repository already uses that name."""
        used = {
            (row.name or "").lower()
            for row in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == kind))
        }
        if snap.repo_name.lower() not in used:
            return snap.repo_name
        path = snap.repo_key.split("/", 1)[-1]
        return path.replace("/", " / ")

    def _list_statuses(self, list_id: str) -> list[str]:
        cached = self._statuses.get(list_id)
        if cached and time.monotonic() - cached[0] < STATUS_CACHE_SECONDS:
            return cached[1]
        data = self._client.get_list(list_id)
        names = [
            str(item["status"])
            for item in data.get("statuses") or []
            if isinstance(item, dict) and item.get("status")
        ]
        self._statuses[list_id] = (time.monotonic(), names)
        return names

    def _remember_error(self, db: Session, snap: Snapshot, message: str) -> None:
        link = db.get(ClickUpLink, (KIND_TASK, str(snap.workflow_id)))
        if link is None:
            return
        link.last_error = message[:1000]
        db.add(link)
        db.commit()
