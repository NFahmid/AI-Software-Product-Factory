"""ClickUp backlog intake: only linked lists are read, ready tasks in order, a task becomes a request,
and the task is told how it went. A fake ClickUp (``httpx.MockTransport``); no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.orm import Session

from gtaf_factory.automation import intake, switch
from gtaf_factory.database.models.automation import AutomationTask, AutomationTaskState
from gtaf_factory.integrations.clickup.client import ClickUpClient, OutOfScope
from gtaf_factory.integrations.clickup.config import ClickUpSettings
from tests.automation.conftest import PERSON, make_repo

ROOT = "9012345678901234"
BACKLOG = "901"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def settings() -> ClickUpSettings:
    return ClickUpSettings(
        clickup_api_token=SecretStr("pk_test_token"), clickup_root_folder_id=ROOT, _env_file=None
    )


def task(
    tid: str,
    *,
    status: str = "ready for ai",
    priority: str | None = None,
    created: int = 1,
    creator: str = "77",
    home: str = BACKLOG,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": tid,
        "name": f"Task {tid}",
        "status": {"status": status},
        "priority": {"id": priority} if priority else None,
        "date_created": str(created),
        "creator": {"id": int(creator), "username": "pat"},
        "list": {"id": home},
        "url": f"https://app.clickup.com/t/{tid}",
        **extra,
    }


class FakeClickUp:
    def __init__(self, tasks: list[dict[str, Any]], statuses: list[str] | None = None) -> None:
        self.tasks = {t["id"]: t for t in tasks}
        self.statuses = statuses or list(intake.RECOMMENDED_STATUSES)
        self.requests: list[httpx.Request] = []
        self.files: dict[str, bytes] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        if request.url.host.endswith("clickup-attachments.com"):
            return httpx.Response(200, content=self.files.get(path, b""))
        if method == "GET" and path == f"/api/v2/list/{BACKLOG}/task":
            wanted = request.url.params.get_list("statuses[]")
            rows = [t for t in self.tasks.values() if not wanted or t["status"]["status"] in wanted]
            return httpx.Response(200, json={"tasks": rows})
        if method == "GET" and path.startswith("/api/v2/task/"):
            return httpx.Response(200, json=self.tasks[path.rsplit("/", 1)[-1]])
        if method == "GET" and path == f"/api/v2/list/{BACKLOG}":
            return httpx.Response(
                200, json={"id": BACKLOG, "statuses": [{"status": s} for s in self.statuses]}
            )
        if method == "PUT" and path.startswith("/api/v2/task/"):
            tid = path.rsplit("/", 1)[-1]
            body = json.loads(request.content or b"{}")
            if tid in self.tasks and "status" in body:
                self.tasks[tid]["status"] = {"status": body["status"]}
            return httpx.Response(200, json={"id": tid})
        if method in ("PUT", "POST"):
            return httpx.Response(200, json={"id": "ok"})
        return httpx.Response(404, json={"err": "not found"})


def client_for(fake: FakeClickUp) -> ClickUpClient:
    c = ClickUpClient(settings(), transport=httpx.MockTransport(fake), sleep=lambda _s: None)
    c.allow_intake_list(BACKLOG)
    return c


def test_only_a_linked_backlog_list_can_be_read() -> None:
    fake = FakeClickUp([task("a1")])
    c = ClickUpClient(settings(), transport=httpx.MockTransport(fake), sleep=lambda _s: None)
    with pytest.raises(OutOfScope):
        c.list_tasks(BACKLOG)
    with pytest.raises(OutOfScope):
        c.set_intake_status("a1", "ai: in progress")  # never read from a linked list
    assert fake.requests == []


def test_a_task_that_lives_in_another_list_is_not_taken() -> None:
    fake = FakeClickUp([task("a1"), task("x9", home="555")])
    found = client_for(fake).list_tasks(BACKLOG, statuses=["ready for ai"])
    assert [t["id"] for t in found] == ["a1"]


def test_ready_tasks_come_most_urgent_then_oldest_and_skip_taken_ones(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = make_repo(db, backlog=BACKLOG)
    session = switch.enable(db, actor=PERSON)
    fake = FakeClickUp(
        [
            task("low", priority="4", created=1),
            task("urgent", priority="1", created=9),
            task("none-old", created=0),
            task("todo", status="to do"),
            task("taken", priority="1", created=1),
        ]
    )
    db.add(
        AutomationTask(
            clickup_task_id="taken",
            title="taken",
            session_id=session.session_id,
            repo_connection_id=conn.connection_id,
            state=AutomationTaskState.RUNNING.value,
        )
    )
    db.flush()
    found = intake.ready_tasks(db, client_for(fake), BACKLOG, pickup="ready for ai")
    assert [t.task_id for t in found] == ["urgent", "low", "none-old"]

    monkeypatch.setattr(intake.app_settings, "automation_allowed_creators", "12, 13")
    assert intake.ready_tasks(db, client_for(fake), BACKLOG, pickup="ready for ai") == []


def test_a_task_becomes_a_request_with_its_usable_files() -> None:
    files = [
        {"title": "mock.png", "url": "https://t1.p.clickup-attachments.com/a/mock.png"},
        {"title": "notes.md", "url": "https://t1.p.clickup-attachments.com/a/notes.md"},
        {"title": "evil.png", "url": "https://evil.example.com/x.png"},
        {"title": "tool.exe", "url": "https://t1.p.clickup-attachments.com/a/tool.exe"},
    ]
    fake = FakeClickUp(
        [task("a1", markdown_description="Add a **dark mode** toggle.", attachments=files)]
    )
    fake.files = {"/a/notes.md": b"Use the brand colours.", "/a/tool.exe": b"MZ"}
    c = client_for(fake)
    c.list_tasks(BACKLOG)
    found = intake.prepare_request(c, intake._task(fake.tasks["a1"], BACKLOG))
    assert found.title == "Task a1"
    assert "dark mode" in found.description and "ClickUp task a1" in found.description
    assert [a.filename for a in found.attachments] == ["notes.md"]
    joined = " ".join(found.skipped)
    assert "mock.png" in joined and "evil.png" in joined and "tool.exe" in joined
    assert not any(r.url.host == "evil.example.com" for r in fake.requests)


def test_the_task_gets_the_first_status_its_list_has_and_a_comment() -> None:
    fake = FakeClickUp([task("a1")], statuses=["to do", "ready for ai", "in review", "complete"])
    c = client_for(fake)
    c.list_tasks(BACKLOG)
    problems = intake.report(
        c, "a1", BACKLOG, statuses=intake.STATUS_MR_READY, comment="Draft MR: !12"
    )
    assert problems == []
    put = [r for r in fake.requests if r.method == "PUT"][0]
    assert json.loads(put.content) == {"status": "in review"}
    post = [r for r in fake.requests if r.method == "POST"][0]
    assert json.loads(post.content)["comment_text"] == "Draft MR: !12"

    missing = intake.report(c, "a1", BACKLOG, statuses=("no such",), comment=None)
    assert missing and "none of the statuses" in missing[0]


def test_a_finished_task_is_not_taken_again_unless_a_person_moved_it_later(db: Session) -> None:
    conn = make_repo(db, backlog=BACKLOG)
    session = switch.enable(db, actor=PERSON)
    finished = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
    for tid, state in (("mr", "MR_READY"), ("failed", "FAILED")):
        db.add(
            AutomationTask(
                clickup_task_id=tid,
                title=tid,
                session_id=session.session_id,
                repo_connection_id=conn.connection_id,
                state=state,
                finished_at=finished,
            )
        )
    db.flush()
    soon = int((finished.timestamp() + 30) * 1000)
    later = int((finished.timestamp() + 3600) * 1000)
    fake = FakeClickUp(
        [task("mr", date_updated=str(later)), task("failed", date_updated=str(soon))]
    )
    assert intake.ready_tasks(db, client_for(fake), BACKLOG, pickup="ready for ai") == []
    fake.tasks["failed"]["date_updated"] = str(later)
    found = intake.ready_tasks(db, client_for(fake), BACKLOG, pickup="ready for ai")
    assert [t.task_id for t in found] == ["failed"]
