"""A deliberately small ClickUp client that can only touch the factory's own corner of ClickUp.

"By no means interfere with anything else" is enforced here, in code, and not left to the callers:

* the client has no delete, no search, no workspace/space listing and no "list everything" call;
* the only folder it reads at the top is the configured root folder; sub-folders are created only
  *inside* it (the parent is always the root, never a parameter) and the answer is checked to be
  there;
* it writes to a folder, list or task only when that id is in its allow-list: ids the factory
  itself created (or adopted from the root folder's own children) and recorded in its database.
  An id it was not given by the database raises ``OutOfScope`` before any request is sent;
* full automation reads tasks only from a repository's backlog list a person linked (recorded in
  the database), and on those tasks may only change the status and add a comment;
* every id that goes into a URL is checked to be a plain ClickUp id (letters, digits, ``-``, ``_``);
* the host is fixed to ``api.clickup.com``.

A person's token can do more than this client does; the restriction is the client's. For a hard
guarantee on ClickUp's side as well, give the token's user access to the one folder only (see the
setup guide).
"""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from gtaf_factory.integrations.clickup.config import API_BASE, ClickUpSettings

_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MAX_ATTEMPTS = 2


class ClickUpError(Exception):
    """A ClickUp call failed (network, authorization, validation). Never carries the token."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OutOfScope(ClickUpError):
    """The call would touch something that is not the factory's own."""


def _checked(value: str, what: str) -> str:
    text = str(value)
    if not _ID.match(text):
        raise OutOfScope(f"refusing a {what} id that is not a plain ClickUp id")
    return text


class ClickUpClient:
    def __init__(
        self,
        settings: ClickUpSettings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Any = time.sleep,
    ) -> None:
        if not settings.enabled:
            raise ClickUpError("ClickUp is not configured")
        self._root = _checked(settings.clickup_root_folder_id, "folder")
        self._http = httpx.Client(
            base_url=API_BASE,
            headers={"Authorization": settings.token, "Content-Type": "application/json"},
            timeout=settings.clickup_timeout_seconds,
            transport=transport,
            follow_redirects=False,
        )
        self._sleep = sleep
        self._transport = transport
        self._folders: set[str] = set()
        self._lists: set[str] = set()
        self._folder_creation_broken = False
        self._space: str | None = None
        self._tasks: set[str] = set()
        #: Backlog ("intake") lists full automation reads, and the tasks read from them.
        self._intake_lists: set[str] = set()
        self._intake_tasks: set[str] = set()

    # ----- scope ------------------------------------------------------------------------------

    @property
    def root_folder_id(self) -> str:
        return self._root

    def allow_folder(self, folder_id: str) -> None:
        """Allow writes inside a sub-folder the factory created or adopted in the root folder."""
        self._folders.add(_checked(folder_id, "folder"))

    def allow_list(self, list_id: str) -> None:
        """Allow writes to a list the factory created or adopted in the root folder."""
        self._lists.add(_checked(list_id, "list"))

    def allow_task(self, task_id: str) -> None:
        """Allow updates to a task the factory created (recorded in its database)."""
        self._tasks.add(_checked(task_id, "task"))

    def allow_intake_list(self, list_id: str) -> None:
        """Allow reading tasks from a backlog list linked to a repository (recorded in the
        database by a person: ``factory automation link-backlog``)."""
        self._intake_lists.add(_checked(list_id, "list"))

    def allow_intake_task(self, task_id: str) -> None:
        """Allow status changes and comments on a backlog task full automation took."""
        self._intake_tasks.add(_checked(task_id, "task"))

    def close(self) -> None:
        self._http.close()

    # ----- the one transport call -------------------------------------------------------------

    def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        last: ClickUpError | None = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                response = self._http.request(method, path, json=body, params=params)
            except httpx.HTTPError as exc:
                raise ClickUpError(f"ClickUp could not be reached ({type(exc).__name__})") from None
            if response.status_code == 429 and attempt + 1 < MAX_ATTEMPTS:
                wait = _retry_after(response)
                self._sleep(wait)
                last = ClickUpError("ClickUp rate limit", status=429)
                continue
            if response.status_code >= 400:
                raise ClickUpError(
                    f"ClickUp answered {response.status_code} to {method} {_shape(path)}: "
                    f"{_detail(response)}",
                    status=response.status_code,
                )
            try:
                data = response.json()
            except ValueError:
                raise ClickUpError("ClickUp sent an answer that is not JSON") from None
            return data if isinstance(data, dict) else {}
        raise last or ClickUpError("ClickUp call failed")

    # ----- reads (the root folder and lists the factory owns) ---------------------------------

    def get_root(self) -> dict[str, Any]:
        """The root folder: its name, space, statuses and what is directly inside it."""
        data = self._call("GET", f"/folder/{self._root}", params={"include_subfolders": "true"})
        if str(data.get("id")) != self._root:
            raise OutOfScope("ClickUp returned a different folder than the configured one")
        space = data.get("space")
        if isinstance(space, dict) and space.get("id"):
            self._space = str(space["id"])
        return data

    def root_lists(self) -> list[dict[str, Any]]:
        """``{"id", "name"}`` of every list directly inside the root folder (never deeper)."""
        return _children(self.get_root().get("lists"))

    def root_folders(self) -> list[dict[str, Any]]:
        """``{"id", "name"}`` of every sub-folder directly inside the root folder."""
        return _children(self.get_root().get("folders"))

    def folder_lists(self, folder_id: str) -> list[dict[str, Any]]:
        """The lists directly inside a sub-folder the factory owns."""
        fid = self._owned_folder(folder_id)
        data = self._call("GET", f"/folder/{fid}")
        return _children(data.get("lists"))

    def get_list(self, list_id: str) -> dict[str, Any]:
        """One list the factory owns, with its statuses."""
        lid = self._owned_list(list_id)
        data = self._call("GET", f"/list/{lid}")
        folder = data.get("folder")
        if isinstance(folder, dict) and str(folder.get("id")) not in {self._root, *self._folders}:
            raise OutOfScope("that list is not inside the root folder")
        return data

    # ----- backlog (intake) lists: read tasks, change their status, comment --------------------

    def list_tasks(
        self, list_id: str, *, statuses: list[str] | None = None, page: int = 0
    ) -> list[dict[str, Any]]:
        """One page (up to 100) of the open, top-level tasks of a linked backlog list."""
        lid = self._intake_list(list_id)
        params: dict[str, Any] = {
            "page": int(page),
            "subtasks": "false",
            "include_closed": "false",
            "order_by": "created",
            "reverse": "true",  # oldest first
        }
        if statuses:
            params["statuses[]"] = [str(s) for s in statuses]
        data = self._call("GET", f"/list/{lid}/task", params=params)
        found = []
        for task in data.get("tasks") or []:
            if not isinstance(task, dict) or not task.get("id"):
                continue
            home = task.get("list")
            if isinstance(home, dict) and str(home.get("id")) != lid:
                continue  # a task only linked into the list lives elsewhere: not ours to take
            self.allow_intake_task(str(task["id"]))
            found.append(task)
        return found

    def get_task(self, task_id: str) -> dict[str, Any]:
        """A backlog task read from a linked list, with its markdown description and files."""
        tid = self._intake_task(task_id)
        data = self._call("GET", f"/task/{tid}", params={"include_markdown_description": "true"})
        home = data.get("list")
        if isinstance(home, dict) and str(home.get("id")) not in self._intake_lists:
            raise OutOfScope("that task is not in a linked backlog list")
        return data

    def set_intake_status(self, task_id: str, status: str) -> dict[str, Any]:
        """Change only the status of a backlog task full automation took."""
        tid = self._intake_task(task_id)
        return self._call("PUT", f"/task/{tid}", {"status": str(status)[:100]})

    def comment_on_intake(self, task_id: str, text: str) -> dict[str, Any]:
        """Add a comment to a backlog task full automation took (nobody is notified by force)."""
        tid = self._intake_task(task_id)
        return self._call(
            "POST", f"/task/{tid}/comment", {"comment_text": text[:9000], "notify_all": False}
        )

    def intake_list_statuses(self, list_id: str) -> list[str]:
        lid = self._intake_list(list_id)
        data = self._call("GET", f"/list/{lid}")
        return [
            str(item["status"]).lower()
            for item in data.get("statuses") or []
            if isinstance(item, dict) and item.get("status")
        ]

    def download_attachment(self, url: str, *, max_bytes: int) -> bytes:
        """The bytes of a file attached to a backlog task (ClickUp's attachment host only)."""
        parts = urlsplit(str(url))
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or not (
            host == "attachments.clickup.com" or host.endswith(".clickup-attachments.com")
        ):
            raise OutOfScope("refusing to download from a host that is not ClickUp's")
        try:
            with httpx.Client(
                timeout=30.0, follow_redirects=False, transport=self._transport
            ) as http:
                with http.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise ClickUpError(
                            f"ClickUp answered {response.status_code} to an attachment download",
                            status=response.status_code,
                        )
                    chunks: list[bytes] = []
                    size = 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise ClickUpError(f"the attachment is larger than {max_bytes} bytes")
                        chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise ClickUpError(
                f"the attachment could not be fetched ({type(exc).__name__})"
            ) from None
        return b"".join(chunks)

    # ----- writes ------------------------------------------------------------------------------

    def create_repo_folder(self, name: str) -> dict[str, Any]:
        """Create a sub-folder inside the root folder (the parent is always the root).

        ClickUp ignores an unknown parent and would then create the folder at the top of the space,
        so the answer is checked; on a mismatch folder creation stops for this process.
        """
        if self._folder_creation_broken:
            raise OutOfScope("sub-folder creation is stopped: ClickUp did not place the last one")
        if self._space is None:
            self.get_root()
        if self._space is None:
            raise ClickUpError("ClickUp did not say which space the folder is in")
        data = self._call(
            "POST",
            f"/space/{_checked(self._space, 'space')}/folder",
            {"name": name[:200], "parent_folder_id": self._root},
        )
        parent = data.get("parent_folder")
        parent_id = parent.get("id") if isinstance(parent, dict) else parent
        if str(parent_id) != self._root:
            self._folder_creation_broken = True
            raise OutOfScope(
                "ClickUp did not put the new folder inside the root folder (are sub-folders "
                "switched on?); an empty folder may have been created at the top of the space"
            )
        if data.get("id"):
            self.allow_folder(str(data["id"]))
        return data

    def create_list(
        self, name: str, content: str = "", folder_id: str | None = None
    ) -> dict[str, Any]:
        """Create a list in the root folder, or in a sub-folder the factory owns."""
        parent = self._root if folder_id is None else self._owned_folder(folder_id)
        body: dict[str, Any] = {"name": name[:200]}
        if content:
            body["markdown_content"] = content
        data = self._call("POST", f"/folder/{parent}/list", body)
        if data.get("id"):
            self.allow_list(str(data["id"]))
        return data

    def create_task(self, list_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        lid = self._owned_list(list_id)
        data = self._call("POST", f"/list/{lid}/task", fields)
        if data.get("id"):
            self.allow_task(str(data["id"]))
        return data

    def update_task(self, task_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        tid = self._owned_task(task_id)
        return self._call("PUT", f"/task/{tid}", fields)

    # ----- guards ------------------------------------------------------------------------------

    def _owned_folder(self, folder_id: str) -> str:
        fid = _checked(folder_id, "folder")
        if fid != self._root and fid not in self._folders:
            raise OutOfScope("that folder was not created by the factory")
        return fid

    def _owned_list(self, list_id: str) -> str:
        lid = _checked(list_id, "list")
        if lid not in self._lists:
            raise OutOfScope("that list was not created by the factory")
        return lid

    def _intake_list(self, list_id: str) -> str:
        lid = _checked(list_id, "list")
        if lid not in self._intake_lists:
            raise OutOfScope("that list is not a linked backlog list")
        return lid

    def _intake_task(self, task_id: str) -> str:
        tid = _checked(task_id, "task")
        if tid not in self._intake_tasks:
            raise OutOfScope("that task was not read from a linked backlog list")
        return tid

    def _owned_task(self, task_id: str) -> str:
        tid = _checked(task_id, "task")
        if tid not in self._tasks:
            raise OutOfScope("that task was not created by the factory")
        return tid


def _children(items: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, dict) and item.get("id") and item.get("name"):
            found.append({"id": str(item["id"]), "name": str(item["name"])})
    return found


def _retry_after(response: httpx.Response) -> float:
    try:
        return min(max(float(response.headers.get("Retry-After", "2")), 0.5), 10.0)
    except ValueError:
        return 2.0


def _shape(path: str) -> str:
    """The path with ids replaced, so a log line says what was called, not on what."""
    words = {"folder", "list", "task", "space"}
    return "/".join(p if p in words or not p else "{id}" for p in path.split("/"))


def _detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return "no details"
    if isinstance(data, dict):
        return str(data.get("err") or data.get("error") or "no details")[:200]
    return "no details"
