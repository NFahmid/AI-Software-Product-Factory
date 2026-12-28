"""ClickUp backlog intake for full automation: which tasks are ready, what each asks for, and
telling the task how it went.

Each enabled repository has one linked backlog list (``factory automation link-backlog``), created
or adopted next to the repository's "Workflows" list. A task in it whose status is the pickup
status (``AUTOMATION_PICKUP_STATUS``, "ready for ai") is ready. The task's title and description
become the workflow's request (fenced as untrusted input downstream, like every request), and its
image and text files become the request's attachments, checked by the same rules as ``--attach``.

On the task the factory only changes the status (to its ``ai: ...`` statuses, ``done``, ``closed``)
and adds comments; the client refuses everything else (``integrations/clickup/client.py``).
"""

from __future__ import annotations

import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.automation import switch
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.automation import AutomationTask, AutomationTaskState
from gtaf_factory.database.models.clickup_link import KIND_FOLDER, KIND_LIST, ClickUpLink
from gtaf_factory.database.models.repo_connection import RepoConnection
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.integrations.clickup.client import ClickUpClient, ClickUpError
from gtaf_factory.integrations.clickup.config import load_settings

logger = get_logger("gtaf.automation.intake")

#: The statuses the factory sets on a backlog task; the first one the list has is used.
STATUS_IN_PROGRESS = ("ai: in progress", "ai in progress", "in progress")
STATUS_MR_READY = ("ai: mr ready", "ai mr ready", "ready for review", "in review", "review")
STATUS_FAILED = ("ai: failed", "ai failed", "failed", "blocked")
STATUS_DONE = ("done", "complete", "completed", "closed")
#: A finished dry run hands the task back as not started.
STATUS_DRY_RUN_DONE = ("to do", "open", "backlog")
STATUS_CLOSED = ("closed", "cancelled", "canceled", "done", "complete")
#: What ``factory clickup check`` asks to add to a backlog list.
RECOMMENDED_STATUSES = (
    "to do",
    "ready for ai",
    "ai: in progress",
    "ai: mr ready",
    "ai: failed",
    "done",
    "closed",
)

#: ClickUp priority id -> rank (urgent first; no priority last).
_PRIORITY_RANK = {"1": 0, "2": 1, "3": 2, "4": 3}


class BacklogLinkError(Exception):
    """The backlog list could not be linked; the message says why."""


@dataclass(frozen=True)
class LinkedBacklog:
    list_id: str
    name: str
    url: str | None
    #: Recommended statuses the list does not have yet (add them in ClickUp).
    missing_statuses: tuple[str, ...] = ()


@dataclass(frozen=True)
class BacklogTask:
    task_id: str
    list_id: str
    title: str
    description: str
    url: str | None
    priority_rank: int
    created_ms: int
    creator_id: str | None
    creator_name: str | None
    attachments: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ref(self) -> dict[str, Any]:
        """What every automatic decision records about the task."""
        return {"id": self.task_id, "url": self.url, "list": self.list_id, "title": self.title}


# ----- the client --------------------------------------------------------------------------------


def clickup_ready() -> str | None:
    """Why ClickUp cannot be used for full automation, or None."""
    settings = load_settings()
    if not settings.token:
        return "CLICKUP_API_TOKEN is not set"
    if not settings.clickup_root_folder_id:
        return "CLICKUP_ROOT_FOLDER_ID is not set"
    if not settings.enabled:
        return "ClickUp is switched off (CLICKUP_ENABLED)"
    return None


def open_client(db: Session, transport: Any = None) -> ClickUpClient:
    """A client allowed to read the linked backlog lists and to touch the tasks automation took."""
    problem = clickup_ready()
    if problem:
        raise ClickUpError(f"ClickUp is not configured: {problem}")
    client = ClickUpClient(load_settings(), transport=transport)
    for folder in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == KIND_FOLDER)):
        client.allow_folder(folder.clickup_id)
    for repo in switch.repos(db):
        if repo.backlog_list_id:
            client.allow_intake_list(repo.backlog_list_id)
    for task_id in db.scalars(select(AutomationTask.clickup_task_id)):
        client.allow_intake_task(task_id)
    return client


# ----- linking a repository's backlog list ------------------------------------------------------


def _repo_identity(conn: RepoConnection) -> tuple[str, str]:
    from urllib.parse import urlsplit

    host = urlsplit(conn.gitlab_url).netloc.lower() or "gitlab"
    project = conn.project_path.strip().strip("/")
    return f"{host}/{project}", project.rsplit("/", 1)[-1] or project


def link_backlog_list(
    db: Session,
    connection_id: uuid.UUID,
    *,
    create: bool = True,
    list_id: str | None = None,
    transport: Any = None,
) -> LinkedBacklog:
    """Create or adopt the repository's backlog list and record it. Does not commit."""
    from gtaf_factory.integrations.clickup.service import ClickUpSync

    conn = db.get(RepoConnection, connection_id)
    if conn is None or conn.archived_at is not None:
        raise BacklogLinkError("No such repository connection.")
    problem = clickup_ready()
    if problem:
        raise BacklogLinkError(f"ClickUp is not configured: {problem}.")
    settings = load_settings()
    client = ClickUpClient(settings, transport=transport)
    try:
        for folder in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == KIND_FOLDER)):
            client.allow_folder(folder.clickup_id)
        for listed in db.scalars(select(ClickUpLink).where(ClickUpLink.kind == KIND_LIST)):
            client.allow_list(listed.clickup_id)
        repo_key, repo_name = _repo_identity(conn)
        if list_id:
            # An existing list a person named: it must be inside the factory's root folder.
            client.allow_list(list_id)
            data = client.get_list(list_id)
            found = {
                "id": str(data.get("id") or list_id),
                "name": str(data.get("name") or ""),
                "url": None,
            }
        else:
            found = ClickUpSync(settings, client).ensure_backlog_list(
                db, repo_key, repo_name, create=create
            )
        linked = LinkedBacklog(str(found["id"]), str(found["name"] or "Backlog"), found.get("url"))
        switch.link_backlog(
            db,
            connection_id=connection_id,
            list_id=linked.list_id,
            name=linked.name,
            url=linked.url,
        )
        client.allow_intake_list(linked.list_id)
        missing = [
            s for s in RECOMMENDED_STATUSES if s not in client.intake_list_statuses(linked.list_id)
        ]
    except ClickUpError as exc:
        raise BacklogLinkError(f"ClickUp: {exc}") from None
    finally:
        client.close()
    return LinkedBacklog(linked.list_id, linked.name, linked.url, tuple(missing))


def missing_statuses(client: ClickUpClient, list_id: str) -> list[str]:
    have = set(client.intake_list_statuses(list_id))
    return [s for s in RECOMMENDED_STATUSES if s not in have]


# ----- reading ready tasks ------------------------------------------------------------------------


def _task(data: dict[str, Any], list_id: str) -> BacklogTask:
    priority = data.get("priority")
    pid = str(priority.get("id")) if isinstance(priority, dict) and priority.get("id") else ""
    raw_creator = data.get("creator")
    creator: dict[str, Any] = raw_creator if isinstance(raw_creator, dict) else {}
    description = str(data.get("markdown_description") or data.get("text_content") or "")
    try:
        created = int(data.get("date_created") or 0)
    except (TypeError, ValueError):
        created = 0
    return BacklogTask(
        task_id=str(data["id"]),
        list_id=list_id,
        title=str(data.get("name") or "").strip() or "(untitled task)",
        description=description.strip(),
        url=data.get("url"),
        priority_rank=_PRIORITY_RANK.get(pid, 9),
        created_ms=created,
        creator_id=str(creator.get("id")) if creator.get("id") is not None else None,
        creator_name=str(creator.get("username") or creator.get("email") or "") or None,
        attachments=[a for a in data.get("attachments") or [] if isinstance(a, dict)],
    )


def allowed_creators(raw: str | None = None) -> set[str]:
    text = app_settings.automation_allowed_creators if raw is None else raw
    return {part.strip() for part in (text or "").split(",") if part.strip()}


def ready_tasks(
    db: Session, client: ClickUpClient, list_id: str, *, pickup: str | None = None
) -> list[BacklogTask]:
    """The tasks of one backlog list that are ready and not taken yet, most urgent and oldest
    first. Tasks by a creator outside ``AUTOMATION_ALLOWED_CREATORS`` (when set) are left alone."""
    wanted = (pickup or app_settings.automation_pickup_status).strip().lower()
    allowed = allowed_creators()
    rows = db.execute(
        select(AutomationTask.clickup_task_id, AutomationTask.state, AutomationTask.finished_at)
    ).all()
    #: Never taken again: open, or ended with a Draft MR.
    taken = {tid for tid, state, _ in rows if state not in _RETAKABLE}
    #: Failed, closed or dry-run before: taken again only once a person touched the task
    #: afterwards.
    ended: dict[str, Any] = {}
    for tid, _state, finished in rows:
        if tid not in taken and finished is not None:
            if tid not in ended or finished > ended[tid]:
                ended[tid] = finished
    found: list[BacklogTask] = []
    page = 0
    while page < 10:  # 1000 tasks is more than one pass needs
        batch = client.list_tasks(list_id, statuses=[wanted], page=page)
        for data in batch:
            status = data.get("status")
            name = str(status.get("status") if isinstance(status, dict) else status or "").lower()
            if name != wanted or str(data["id"]) in taken:
                continue
            last = ended.get(str(data["id"]))
            if last is not None and not _touched_after(data, last):
                continue
            task = _task(data, list_id)
            if allowed and task.creator_id not in allowed:
                continue
            found.append(task)
        if len(batch) < 100:
            break
        page += 1
    found.sort(key=lambda t: (t.priority_rank, t.created_ms, t.task_id))
    return found


#: Ended states a person may hand over again by moving the task back to ready.
_RETAKABLE = (
    AutomationTaskState.FAILED.value,
    AutomationTaskState.CLOSED.value,
    AutomationTaskState.DRY_RUN.value,
)

#: A failed task counts as moved back to ready by a person only when ClickUp says it changed this
#: long after the factory finished it (the factory's own status change and comment come within
#: seconds; a person moving it back a couple of minutes later must still count).
RETAKE_MARGIN_SECONDS = 60


def _touched_after(data: dict[str, Any], finished: Any) -> bool:
    try:
        updated_ms = int(data.get("date_updated") or 0)
    except (TypeError, ValueError):
        return False
    return updated_ms / 1000.0 > finished.timestamp() + RETAKE_MARGIN_SECONDS


# ----- a task becomes a request -------------------------------------------------------------------


@dataclass
class PreparedRequest:
    title: str
    description: str
    attachments: list[Any]
    #: Files that could not be used, and why (said in the task's comment).
    skipped: list[str] = field(default_factory=list)


def prepare_request(client: ClickUpClient, task: BacklogTask) -> PreparedRequest:
    """The workflow's request from the task: its full text, and its usable files."""
    from gtaf_factory.orchestrator.attachments.intake import (
        AttachmentError,
        AttachmentLimits,
        check_set,
        load_attachment,
        safe_filename,
    )

    detail = client.get_task(task.task_id)
    full = _task(detail, task.list_id)
    limits = AttachmentLimits.from_settings()
    body = full.description or full.title
    description = f"{full.title}\n\n{body}".strip() if body != full.title else full.title
    description += f"\n\n(ClickUp task {full.task_id}{': ' + full.url if full.url else ''})"
    attachments: list[Any] = []
    skipped: list[str] = []
    with tempfile.TemporaryDirectory(prefix="gtaf-intake-") as tmp:
        for item in full.attachments[: limits.max_files]:
            name = safe_filename(str(item.get("title") or item.get("id") or "file"))
            url = str(item.get("url") or "")
            try:
                data = client.download_attachment(
                    url, max_bytes=max(limits.max_image_bytes, limits.max_text_bytes)
                )
                path = Path(tmp) / name
                path.write_bytes(data)
                attachments.append(load_attachment(path, limits=limits))
            except (ClickUpError, AttachmentError, OSError) as exc:
                skipped.append(f"{name}: {exc}")
        try:
            attachments = check_set(attachments, limits)
        except AttachmentError as exc:
            skipped.append(f"all files: {exc}")
            attachments = []
    return PreparedRequest(full.title[:200], description, attachments, skipped)


# ----- telling the task how it went --------------------------------------------------------------


def _pick(available: list[str], choices: tuple[str, ...]) -> str | None:
    return next((c for c in choices if c in available), None)


def report(
    client: ClickUpClient,
    task_id: str,
    list_id: str,
    *,
    statuses: tuple[str, ...] | None,
    comment: str | None,
) -> list[str]:
    """Set the first available status of ``statuses`` and add ``comment``. Never raises: returns
    what went wrong (the workflow's own state is what counts)."""
    problems: list[str] = []
    client.allow_intake_task(task_id)
    if statuses:
        try:
            chosen = _pick(client.intake_list_statuses(list_id), statuses)
            if chosen:
                client.set_intake_status(task_id, chosen)
            else:
                problems.append(f"the list has none of the statuses {', '.join(statuses)}")
        except ClickUpError as exc:
            problems.append(f"status: {exc}")
    if comment:
        try:
            client.comment_on_intake(task_id, comment)
        except ClickUpError as exc:
            problems.append(f"comment: {exc}")
    for problem in problems:
        logger.warning("ClickUp task %s: %s", task_id, problem)
    return problems


__all__ = [
    "RECOMMENDED_STATUSES",
    "STATUS_CLOSED",
    "STATUS_DRY_RUN_DONE",
    "STATUS_DONE",
    "STATUS_FAILED",
    "STATUS_IN_PROGRESS",
    "STATUS_MR_READY",
    "BacklogLinkError",
    "BacklogTask",
    "LinkedBacklog",
    "PreparedRequest",
    "allowed_creators",
    "clickup_ready",
    "link_backlog_list",
    "missing_statuses",
    "open_client",
    "prepare_request",
    "ready_tasks",
    "report",
]
