"""Workflow -> ClickUp, against a fake ClickUp and a rolled-back database."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Approval, RepoConnection
from gtaf_factory.database.models.approval import ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.database.models.clickup_link import KIND_LIST, KIND_TASK, ClickUpLink
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.integrations.clickup.client import ClickUpClient, ClickUpError
from gtaf_factory.integrations.clickup.config import ClickUpSettings
from gtaf_factory.integrations.clickup.service import CREATED, UNCHANGED, UPDATED, ClickUpSync
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from tests.local_copies.conftest import make_workflow

ROOT = "9012345678901234"
DEFAULT_STATUSES = ["open", "in progress", "closed"]


class FakeClickUp:
    """Just enough of ClickUp: the root folder, its sub-folders, their lists and the tasks."""

    SPACE = "555"

    def __init__(
        self, statuses: list[str] | None = None, existing: list[str] | None = None
    ) -> None:
        self.statuses = statuses if statuses is not None else DEFAULT_STATUSES
        self.lists: dict[str, str] = {}
        self.list_folder: dict[str, str] = {}
        for name in existing or []:
            lid = str(len(self.lists) + 100)
            self.lists[lid] = name
            self.list_folder[lid] = ROOT
        self.folders: dict[str, str] = {}
        self.strays: dict[str, str] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next: tuple[int, str] | None = None
        self.fail_task_create = False
        self.ignore_parent = False
        self._n = 0
        self._f = 0

    def add_folder(self, name: str) -> str:
        self._f += 1
        fid = f"8{self._f}"
        self.folders[fid] = name
        return fid

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2")
        self.calls.append((request.method, path))
        if self.fail_next:
            status, err = self.fail_next
            self.fail_next = None
            return httpx.Response(status, json={"err": err})
        body = json.loads(request.content) if request.content else {}
        if (request.method, path) == ("GET", f"/folder/{ROOT}"):
            return httpx.Response(
                200,
                json={
                    "id": ROOT,
                    "space": {"id": self.SPACE},
                    "lists": [
                        {"id": i, "name": n}
                        for i, n in self.lists.items()
                        if self.list_folder[i] == ROOT
                    ],
                    "folders": [{"id": i, "name": n} for i, n in self.folders.items()],
                },
            )
        m = re.fullmatch(r"/folder/(\w+)", path)
        if m and request.method == "GET" and m[1] in self.folders:
            return httpx.Response(
                200,
                json={
                    "id": m[1],
                    "lists": [
                        {"id": i, "name": n}
                        for i, n in self.lists.items()
                        if self.list_folder[i] == m[1]
                    ],
                },
            )
        if (request.method, path) == ("POST", f"/space/{self.SPACE}/folder"):
            if self.ignore_parent:  # lands at the top of the space, not inside the root
                self._f += 1
                fid = f"7{self._f}"
                self.strays[fid] = body["name"]
                answer: dict[str, Any] = {"id": fid, "name": body["name"]}
            else:
                fid = self.add_folder(body["name"])
                answer = {"id": fid, "name": body["name"], "parent_folder": {"id": ROOT}}
            return httpx.Response(200, json=answer)
        m = re.fullmatch(r"/folder/(\w+)/list", path)
        if m and request.method == "POST":
            self._n += 1
            lid = f"9{self._n}"
            self.lists[lid] = body["name"]
            self.list_folder[lid] = m[1]
            return httpx.Response(200, json={"id": lid, "name": body["name"]})
        m = re.fullmatch(r"/list/(\w+)", path)
        if m and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": m[1],
                    "folder": {"id": self.list_folder.get(m[1], ROOT)},
                    "statuses": [{"status": s} for s in self.statuses],
                },
            )
        m = re.fullmatch(r"/list/(\w+)/task", path)
        if m and request.method == "POST":
            if self.fail_task_create:
                return httpx.Response(500, json={"err": "boom"})
            self._n += 1
            tid = f"t{self._n}"
            self.tasks[tid] = {"list": m[1], **body}
            return httpx.Response(200, json={"id": tid, "url": f"https://app.clickup.com/t/{tid}"})
        m = re.fullmatch(r"/task/(\w+)", path)
        if m and request.method == "PUT":
            if m[1] not in self.tasks:
                return httpx.Response(404, json={"err": "Task not found"})
            self.tasks[m[1]].update(body)
            return httpx.Response(200, json={"id": m[1]})
        return httpx.Response(500, json={"err": f"unexpected {request.method} {path}"})

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET"]


def settings(**extra: Any) -> ClickUpSettings:
    extra.setdefault("clickup_repo_container", "list")
    return ClickUpSettings(
        clickup_api_token=SecretStr("pk_test"), clickup_root_folder_id=ROOT, _env_file=None, **extra
    )


def make_sync(fake: FakeClickUp, **extra: Any) -> ClickUpSync:
    cfg = settings(**extra)
    client = ClickUpClient(cfg, transport=httpx.MockTransport(fake), sleep=lambda _s: None)
    return ClickUpSync(cfg, client)


def connection(db: Session, project_path: str) -> RepoConnection:
    row = RepoConnection(
        label="label " + uuid.uuid4().hex[:6],
        gitlab_url="https://gitlab.example.com",
        project_path=project_path,
        base_branch="main",
        bot_name="bot",
        bot_email="bot@example.invalid",
        created_by="tester",
    )
    db.add(row)
    db.flush()
    return row


def workflow(db: Session, project: str = "group/bookreader-flutter", **kw: Any):
    conn = connection(db, project) if project else None
    kw.setdefault("current_state", WorkflowState.PM_RUNNING)
    wf = make_workflow(
        db,
        name=kw.pop("name", "Add bookmarks"),
        created_by=kw.pop("created_by", "alice@example.com"),
        repo_connection_id=conn.connection_id if conn else None,
        **kw,
    )
    db.commit()
    return wf


def approve(db: Session, wf, kind: ApprovalType, by: str, comment: str | None = None) -> None:
    db.add(
        Approval(
            workflow_id=wf.workflow_id,
            approval_type=kind,
            decision=ApprovalDecision.APPROVED,
            approved_by=by,
            comment=comment,
        )
    )
    db.commit()


def link(db: Session, kind: str, key: str) -> ClickUpLink | None:
    return db.get(ClickUpLink, (kind, key))


def body_of(fake: FakeClickUp, task_id: str | None = None) -> str:
    task = fake.tasks[task_id] if task_id else next(iter(fake.tasks.values()))
    return task["markdown_content"]


def test_the_first_sync_makes_the_repo_list_and_the_task(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    result = make_sync(fake).sync(db, wf.workflow_id)
    assert result.outcome == CREATED
    assert list(fake.lists.values()) == ["bookreader-flutter"]
    (task,) = fake.tasks.values()
    assert task["name"] == f"Add bookmarks [wf-{str(wf.workflow_id)[:8]}]"
    assert "alice@example.com" in task["markdown_content"]
    assert task["status"] == "open"  # PM_RUNNING -> intake -> 'backlog' | 'to do' | 'open'
    assert link(db, KIND_TASK, str(wf.workflow_id)).clickup_id == "t2"
    assert link(db, KIND_LIST, "gitlab.example.com/group/bookreader-flutter") is not None


def test_a_second_sync_with_nothing_new_sends_nothing(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    sync = make_sync(fake)
    sync.sync(db, wf.workflow_id)
    before = len(fake.writes)
    assert sync.sync(db, wf.workflow_id).outcome == UNCHANGED
    assert len(fake.writes) == before


def test_a_new_state_updates_the_same_task_and_its_status(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    sync = make_sync(fake)
    sync.sync(db, wf.workflow_id)
    wf.current_state = WorkflowState.ENGINEERING_RUNNING
    db.commit()
    assert sync.sync(db, wf.workflow_id).outcome == UPDATED
    (task,) = fake.tasks.values()
    assert task["status"] == "in progress"
    assert "`ENGINEERING_RUNNING`" in task["markdown_content"]
    assert len(fake.tasks) == 1


def test_workflows_of_one_repo_share_a_list_and_other_repos_get_their_own(db: Session) -> None:
    fake = FakeClickUp()
    sync = make_sync(fake)
    a = workflow(db, "group/one")
    sync.sync(db, a.workflow_id)
    b = make_workflow(
        db,
        name="Second",
        created_by="bob@example.com",
        repo_connection_id=a.repo_connection_id,
        current_state=WorkflowState.PM_RUNNING,
    )
    db.commit()
    sync.sync(db, b.workflow_id)
    c = workflow(db, "group/two")
    sync.sync(db, c.workflow_id)
    assert sorted(fake.lists.values()) == ["one", "two"]
    assert len(fake.tasks) == 3


def test_two_repos_with_the_same_name_get_distinct_lists(db: Session) -> None:
    fake = FakeClickUp()
    sync = make_sync(fake)
    sync.sync(db, workflow(db, "team-a/app").workflow_id)
    sync.sync(db, workflow(db, "team-b/app").workflow_id)
    assert sorted(fake.lists.values()) == ["app", "team-b / app"]


def test_the_same_path_on_another_gitlab_host_is_another_repository(db: Session) -> None:
    fake = FakeClickUp()
    sync = make_sync(fake)
    first = workflow(db, "group/app")
    other = workflow(db, "group/app-two")
    other_conn = db.get(RepoConnection, other.repo_connection_id)
    other_conn.project_path = "group/app"
    other_conn.gitlab_url = "https://gitlab.other.example"
    db.commit()
    sync.sync(db, first.workflow_id)
    sync.sync(db, other.workflow_id)
    assert len(fake.lists) == 2
    assert link(db, KIND_LIST, "gitlab.example.com/group/app") is not None
    assert link(db, KIND_LIST, "gitlab.other.example/group/app") is not None


def test_an_existing_list_with_the_repo_name_is_adopted_not_duplicated(db: Session) -> None:
    fake = FakeClickUp(existing=["Bookreader-Flutter", "Other"])
    wf = workflow(db)
    make_sync(fake).sync(db, wf.workflow_id)
    assert len(fake.lists) == 2  # nothing was created
    assert link(db, KIND_LIST, "gitlab.example.com/group/bookreader-flutter").clickup_id == "100"
    assert fake.tasks["t1"]["list"] == "100"


def test_only_the_root_folder_and_its_own_ids_are_ever_called(db: Session) -> None:
    fake = FakeClickUp(existing=["unrelated"])
    sync = make_sync(fake)
    wf = workflow(db)
    sync.sync(db, wf.workflow_id)
    wf.current_state = WorkflowState.REVIEW_RUNNING
    db.commit()
    sync.sync(db, wf.workflow_id)
    allowed = [
        re.compile(rf"/folder/{ROOT}"),
        re.compile(rf"/folder/{ROOT}/list"),
        re.compile(r"/list/91"),
        re.compile(r"/list/91/task"),
        re.compile(r"/task/t2"),
    ]
    for _method, path in fake.calls:
        assert any(p.fullmatch(path) for p in allowed), path
    assert "unrelated" in fake.lists.values()
    assert all(m in {"GET", "POST", "PUT"} for m, _ in fake.calls)  # never DELETE


def test_a_task_deleted_in_clickup_is_recreated(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    sync = make_sync(fake)
    sync.sync(db, wf.workflow_id)
    fake.tasks.clear()
    wf.current_state = WorkflowState.DESIGN_RUNNING
    db.commit()
    assert sync.sync(db, wf.workflow_id).outcome == CREATED
    assert len(fake.tasks) == 1
    assert len(fake.lists) == 1


def test_a_clickup_failure_is_recorded_then_a_retry_updates_without_duplicating(
    db: Session,
) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    sync = make_sync(fake)
    sync.sync(db, wf.workflow_id)
    wf.current_state = WorkflowState.DESIGN_RUNNING
    db.commit()
    fake.fail_next = (500, "ClickUp exploded")
    with pytest.raises(ClickUpError):
        sync.sync(db, wf.workflow_id)
    assert "500" in (link(db, KIND_TASK, str(wf.workflow_id)).last_error or "")
    assert sync.sync(db, wf.workflow_id).outcome == UPDATED
    assert link(db, KIND_TASK, str(wf.workflow_id)).last_error is None
    assert len(fake.tasks) == 1


def test_a_failed_first_sync_leaves_no_links_and_a_retry_adopts_the_list(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    sync = make_sync(fake)
    fake.fail_task_create = True
    with pytest.raises(ClickUpError):
        sync.sync(db, wf.workflow_id)
    assert db.scalars(select(ClickUpLink)).all() == []
    assert len(fake.lists) == 1  # the list exists in ClickUp...
    fake.fail_task_create = False
    sync.sync(db, wf.workflow_id)  # ...and is adopted, not duplicated
    assert len(fake.lists) == 1 and len(fake.tasks) == 1


def test_a_list_without_the_wanted_status_leaves_the_status_alone(db: Session) -> None:
    fake = FakeClickUp(statuses=["weird one", "weird two"])
    wf = workflow(db)
    make_sync(fake).sync(db, wf.workflow_id)
    (task,) = fake.tasks.values()
    assert "status" not in task


def test_the_preferred_status_name_wins_when_the_folder_has_it(db: Session) -> None:
    fake = FakeClickUp(statuses=["Backlog", "Awaiting approval", "In progress"])
    wf = workflow(db)
    make_sync(fake).sync(db, wf.workflow_id)
    assert next(iter(fake.tasks.values()))["status"] == "Backlog"


def test_who_approved_what_is_in_the_task(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db, current_state=WorkflowState.ENGINEERING_RUNNING)
    approve(db, wf, ApprovalType.PRODUCT_APPROVAL, "pm.person@example.com")
    approve(db, wf, ApprovalType.DESIGN_APPROVAL, "design.person@example.com")
    make_sync(fake).sync(db, wf.workflow_id)
    text = body_of(fake)
    assert "Workflow started | alice@example.com" in text
    assert "User story (product) decision: **approved** | pm.person@example.com" in text
    assert "Design decision: **approved** | design.person@example.com" in text
    assert "none recorded" not in text


def test_a_missing_design_approval_is_explained_not_blank(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db, current_state=WorkflowState.ENGINEERING_RUNNING)
    approve(db, wf, ApprovalType.PRODUCT_APPROVAL, "pm.person@example.com")
    make_sync(fake).sync(db, wf.workflow_id)
    assert "none recorded: the design approval step is optional" in body_of(fake)


def test_the_merge_request_link_is_in_the_task(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db, current_state=WorkflowState.AWAITING_HUMAN_REVIEW)
    url = "https://gitlab.example.com/group/bookreader-flutter/-/merge_requests/12"
    ArtefactService(db).create(
        wf.workflow_id,
        ArtefactType.MERGE_REQUEST,
        {
            "mr_url": url,
            "mr_iid": 12,
            "title": "Draft: Bookmarks",
            "source_branch": "ai/x",
            "target_branch": "main",
        },
        produced_by="test",
    )
    db.commit()
    make_sync(fake).sync(db, wf.workflow_id)
    assert f"[!12 Draft: Bookmarks]({url})" in body_of(fake)
    assert next(iter(fake.tasks.values()))["status"] == "in progress"


def test_a_review_page_link_appears_only_when_one_is_configured(db: Session) -> None:
    wf = workflow(db)
    fake = FakeClickUp()
    make_sync(fake).sync(db, wf.workflow_id)
    assert "Review page" not in body_of(fake)  # nothing public to link to, so no line at all
    wf2 = workflow(db, "group/other")
    fake2 = FakeClickUp()
    make_sync(fake2, clickup_review_url_template="https://review.example.com/w/{workflow_id}").sync(
        db, wf2.workflow_id
    )
    assert f"https://review.example.com/w/{wf2.workflow_id}" in body_of(fake2)


def test_secrets_never_reach_clickup(db: Session) -> None:
    secret = "glpat-" + "abcdefghij0123456789"
    fake = FakeClickUp()
    wf = workflow(db, name=f"Use token {secret}")
    approve(db, wf, ApprovalType.PRODUCT_APPROVAL, "pm@example.com", comment=f"key {secret}")
    make_sync(fake).sync(db, wf.workflow_id)
    assert secret not in json.dumps(fake.tasks)


def test_a_workflow_on_the_default_repository_still_gets_a_list(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db, project="")
    make_sync(fake).sync(db, wf.workflow_id)
    assert len(fake.lists) == 1 and len(fake.tasks) == 1


def test_an_unknown_workflow_is_skipped(db: Session) -> None:
    fake = FakeClickUp()
    assert make_sync(fake).sync(db, uuid.uuid4()).outcome == "skipped"
    assert fake.calls == []


def test_a_workflow_that_was_only_created_gets_its_card_when_the_pm_agent_starts(
    db: Session,
) -> None:
    fake = FakeClickUp()
    wf = workflow(db, current_state=WorkflowState.NEW)
    sync = make_sync(fake)
    assert sync.sync(db, wf.workflow_id).outcome == "skipped"
    assert fake.calls == []
    wf.current_state = WorkflowState.PM_RUNNING
    db.commit()
    assert sync.sync(db, wf.workflow_id).outcome == CREATED


def test_a_real_commit_queues_the_workflow_and_a_rollback_does_not(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from sqlalchemy import event

    from gtaf_factory.integrations.clickup import hooks

    queued: list[uuid.UUID] = []
    monkeypatch.setattr(hooks, "_get_dispatcher", lambda: SimpleNamespace(submit=queued.append))
    event.listen(db, "after_flush", hooks._collect)
    event.listen(db, "after_commit", hooks._queue)
    event.listen(db, "after_rollback", hooks._forget)

    wf = make_workflow(db, name="Hooked")
    db.rollback()  # the workflow is never committed: nothing may be queued
    assert queued == []

    wf = make_workflow(db, name="Hooked again")
    approve(db, wf, ApprovalType.PRODUCT_APPROVAL, "pm@example.com")  # commits
    assert queued == [wf.workflow_id]


def test_the_installed_hook_sees_a_session_that_is_not_sessionlocal(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI builds its own sessions: the installed hook must still see their commits."""
    from types import SimpleNamespace

    from sqlalchemy import event

    from gtaf_factory.integrations.clickup import hooks

    queued: list[uuid.UUID] = []
    monkeypatch.setattr(hooks, "_get_dispatcher", lambda: SimpleNamespace(submit=queued.append))
    monkeypatch.setattr(hooks, "_installed", False)
    monkeypatch.delenv(hooks.ENV_KILL_SWITCH)
    monkeypatch.setattr(hooks, "load_settings", lambda: settings())
    assert hooks.install_if_enabled() is True
    try:
        wf = workflow(db)  # the helper commits through a plain Session
        assert wf.workflow_id in queued
    finally:
        event.remove(Session, "after_flush", hooks._collect)
        event.remove(Session, "after_commit", hooks._queue)
        event.remove(Session, "after_rollback", hooks._forget)


# ----- folder mode: <root>/<repo>/Workflows -------------------------------------------------------


def folder_sync(fake: FakeClickUp) -> ClickUpSync:
    return make_sync(fake, clickup_repo_container="folder")


def test_folder_mode_makes_a_subfolder_per_repo_with_a_workflows_list(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    assert folder_sync(fake).sync(db, wf.workflow_id).outcome == CREATED
    assert list(fake.folders.values()) == ["bookreader-flutter"]
    assert list(fake.lists.values()) == ["Workflows"]
    (fid,) = fake.folders
    assert fake.list_folder["91"] == fid
    assert next(iter(fake.tasks.values()))["list"] == "91"
    assert link(db, "FOLDER", "gitlab.example.com/group/bookreader-flutter").clickup_id == fid
    assert link(db, KIND_LIST, "gitlab.example.com/group/bookreader-flutter").parent_id == fid


def test_folder_mode_reuses_the_repo_folder_for_later_workflows(db: Session) -> None:
    fake = FakeClickUp()
    sync = folder_sync(fake)
    a = workflow(db, "group/one")
    sync.sync(db, a.workflow_id)
    b = make_workflow(
        db,
        name="Second",
        created_by="bob@example.com",
        repo_connection_id=a.repo_connection_id,
        current_state=WorkflowState.PM_RUNNING,
    )
    db.commit()
    sync.sync(db, b.workflow_id)
    sync.sync(db, workflow(db, "group/two").workflow_id)
    assert sorted(fake.folders.values()) == ["one", "two"]
    assert len(fake.lists) == 2 and len(fake.tasks) == 3


def test_folder_mode_adopts_an_existing_repo_folder_and_its_workflows_list(db: Session) -> None:
    fake = FakeClickUp()
    fid = fake.add_folder("Bookreader-Flutter")
    fake.lists["300"] = "workflows"
    fake.list_folder["300"] = fid
    make = folder_sync(fake)
    make.sync(db, workflow(db).workflow_id)
    assert len(fake.folders) == 1 and len(fake.lists) == 1  # nothing was created
    assert next(iter(fake.tasks.values()))["list"] == "300"


def test_folder_mode_only_writes_inside_the_root_and_its_own_folders(db: Session) -> None:
    fake = FakeClickUp(existing=["unrelated"])
    fake.add_folder("someone elses folder")
    sync = folder_sync(fake)
    wf = workflow(db)
    sync.sync(db, wf.workflow_id)
    wf.current_state = WorkflowState.REVIEW_RUNNING
    db.commit()
    sync.sync(db, wf.workflow_id)
    assert not any(m == "DELETE" for m, _ in fake.calls)
    mine = next(f for f, n in fake.folders.items() if n == "bookreader-flutter")
    for method, path in fake.writes:
        assert (method, path) in {
            ("POST", f"/space/{fake.SPACE}/folder"),
            ("POST", f"/folder/{mine}/list"),
            ("POST", "/list/91/task"),
            ("PUT", "/task/t2"),
        }, (method, path)
    assert "unrelated" in fake.lists.values()


def test_folder_mode_stops_when_clickup_ignores_the_parent(db: Session) -> None:
    fake = FakeClickUp()
    fake.ignore_parent = True
    sync = folder_sync(fake)
    first = workflow(db, "group/one")
    with pytest.raises(ClickUpError):
        sync.sync(db, first.workflow_id)
    assert db.scalars(select(ClickUpLink)).all() == []
    # a second try in the same process must not create another stray folder
    with pytest.raises(ClickUpError):
        sync.sync(db, first.workflow_id)
    assert len(fake.strays) == 1 and fake.folders == {}
    assert fake.tasks == {}


def test_folder_mode_after_a_restart_still_updates_the_same_task(db: Session) -> None:
    fake = FakeClickUp()
    wf = workflow(db)
    folder_sync(fake).sync(db, wf.workflow_id)
    wf.current_state = WorkflowState.ENGINEERING_RUNNING
    db.commit()
    # a new process: a fresh client that knows nothing but the database
    assert folder_sync(fake).sync(db, wf.workflow_id).outcome == UPDATED
    assert len(fake.tasks) == 1 and len(fake.folders) == 1
