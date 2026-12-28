"""The real backend behind the real server: workflow summary, files, side-by-side rows, compare."""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.review_viewer.backend import BadRequest, NotFound
from gtaf_factory.factory_common.review_viewer.server import ViewerServer
from gtaf_factory.orchestrator.local_copies.diffs import LocalCopyDiffs
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig
from gtaf_factory.orchestrator.local_copies.viewer_backend import LocalCopyViewerBackend
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import BRANCH, HOST, Env

SECRET = "glpat-" + "backend-leak-0123456789"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def backend_for(env: Env, db: Session) -> LocalCopyViewerBackend:
    @contextmanager
    def session() -> Iterator[Session]:
        try:
            yield db
        finally:
            db.rollback()

    diffs = LocalCopyDiffs(
        session,
        LocalCopyConfig(enabled=True, root=env.root),
        host=HOST,
        gitlab_for=lambda _c: env.gitlab,
    )
    return LocalCopyViewerBackend(session, diffs, host=HOST)


def seeded(env: Env, db: Session):  # type: ignore[no-untyped-def]
    """A workflow with two synced iterations (the second adds a file holding a token)."""
    service = env.service(db)
    wf = make_workflow(db)
    base = env.remote_sha("main")
    service.prepare(wf.workflow_id, env.identity, env.gitlab)
    sha1 = env.push_commit(BRANCH, "one.py", "def one():\n    return 1\n")
    service.sync_iteration(wf.workflow_id, env.run(1, sha1, base), env.gitlab)
    sha2 = env.push_commit(BRANCH, "two.py", f"TOKEN = '{SECRET}'\nx = 2\n")
    service.sync_iteration(wf.workflow_id, env.run(2, sha2, base), env.gitlab)
    service.close()
    return service, wf, (sha1, sha2)


@pytest.fixture
def served(env: Env, db: Session) -> Iterator[tuple[ViewerServer, Any, Any]]:
    service, wf, _ = seeded(env, db)
    server = ViewerServer(backend_for(env, db), token="tok")
    server.start()
    yield server, service, wf
    server.stop()


def fetch(server: ViewerServer, path: str, headers: dict[str, str] | None = None):  # type: ignore[no-untyped-def]
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    try:
        conn.request("GET", path, headers={"Cookie": "factory_viewer=tok", **(headers or {})})
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def test_the_summary_shows_the_version_and_a_stable_etag(env: Env, db: Session, served) -> None:  # type: ignore[no-untyped-def]
    server, _, wf = served
    status, headers, body = fetch(server, f"/api/workflows/{wf.workflow_id}")
    data = json.loads(body)
    assert status == 200 and data["version"]["status"] == "IN_PROGRESS"
    assert data["local_copy"]["status"] == "ACTIVE" and headers["ETag"] == f'"{data["etag"]}"'
    status, _, body = fetch(
        server, f"/api/workflows/{wf.workflow_id}", {"If-None-Match": headers["ETag"]}
    )
    assert status == 304 and body == b""


def test_files_and_side_by_side_rows_come_from_the_local_copy(
    env: Env, db: Session, served
) -> None:  # type: ignore[no-untyped-def]
    server, _, wf = served
    status, _, body = fetch(
        server, f"/api/workflows/{wf.workflow_id}/files?iteration=2&against=base"
    )
    files = json.loads(body)
    assert status == 200 and files["source"] == "local"
    assert sorted(f["path"] for f in files["files"]) == ["one.py", "two.py"]
    status, _, body = fetch(
        server, f"/api/workflows/{wf.workflow_id}/diff?iteration=2&against=base&path=one.py"
    )
    diff = json.loads(body)
    assert status == 200 and diff["total"] == 3
    assert [r["kind"] for r in diff["rows"]] == ["hunk", "add", "add"]
    assert diff["rows"][1]["new_text"] == "def one():" and diff["rows"][1]["new_no"] == 1
    status, _, body = fetch(
        server, f"/api/workflows/{wf.workflow_id}/files?iteration=2&against=previous"
    )
    assert [f["path"] for f in json.loads(body)["files"]] == ["two.py"]


def test_a_token_in_a_file_never_reaches_the_page(env: Env, db: Session, served) -> None:  # type: ignore[no-untyped-def]
    server, _, wf = served
    status, _, body = fetch(
        server, f"/api/workflows/{wf.workflow_id}/diff?iteration=2&against=base&path=two.py"
    )
    assert status == 200
    text = body.decode()
    assert SECRET not in text and "backend-leak" not in text and "REDACTED" in text.upper()


def test_a_file_that_was_not_changed_is_a_404_and_pages_are_clamped(
    env: Env, db: Session, served
) -> None:  # type: ignore[no-untyped-def]
    server, _, wf = served
    for path in ("README.md", "..%2FREADME.md", "app.py"):
        status, _, _ = fetch(
            server, f"/api/workflows/{wf.workflow_id}/diff?iteration=2&against=base&path={path}"
        )
        assert status == 404, path
    status, _, body = fetch(
        server,
        f"/api/workflows/{wf.workflow_id}/diff?iteration=2&against=base&path=two.py&offset=1&limit=1",
    )
    page = json.loads(body)
    assert (
        status == 200
        and len(page["rows"]) == 1
        and page["offset"] == 1
        and page["next_offset"] == 2
    )


def test_an_iteration_that_does_not_exist_is_a_404_with_a_reason(
    env: Env, db: Session, served
) -> None:  # type: ignore[no-untyped-def]
    server, _, wf = served
    status, _, body = fetch(
        server, f"/api/workflows/{wf.workflow_id}/files?iteration=7&against=base"
    )
    assert status == 404 and "iteration 7" in json.loads(body)["message"]


def test_two_versions_are_compared_through_the_api(env: Env, db: Session, served) -> None:  # type: ignore[no-untyped-def]
    server, service, first = served
    service.decide_version(first.workflow_id, save=True, actor="a@b.c")
    other = make_workflow(db)
    service.prepare(other.workflow_id, env.identity, env.gitlab)
    sha = env.push_commit("ai-factory/US-002-c", "c.py", "c = 3\n")
    service.sync_iteration(
        other.workflow_id,
        env.run(1, sha, env.remote_sha("main"), branch="ai-factory/US-002-c", story_id="US-002"),
        env.gitlab,
    )
    service.close()
    (copy,) = service.list_copies()
    versions = {v.workflow_id: v for v in service.list_versions(copy.copy_id)}
    a, b = versions[first.workflow_id].version_id, versions[other.workflow_id].version_id
    status, _, body = fetch(server, f"/api/versions/{a}/compare/{b}/files")
    files = json.loads(body)
    assert status == 200 and sorted(f["path"] for f in files["files"]) == [
        "c.py",
        "one.py",
        "two.py",
    ]
    status, _, body = fetch(server, f"/api/versions/{a}/compare/{b}/diff?path=c.py")
    assert status == 200 and json.loads(body)["rows"][1]["new_text"] == "c = 3"


def test_the_backend_rejects_nonsense_without_touching_git(env: Env, db: Session) -> None:
    backend = backend_for(env, db)
    wf = make_workflow(db)
    with pytest.raises(BadRequest):
        backend.files(wf.workflow_id, 1, "sideways")
    with pytest.raises(BadRequest):
        backend.files(wf.workflow_id, 0, "base")
    with pytest.raises(BadRequest):
        backend.file_diff(wf.workflow_id, 1, "base", "", 0, 10)
    with pytest.raises(NotFound):
        backend.files(wf.workflow_id, 1, "base")  # no copy and no stored data
    with pytest.raises(NotFound):
        backend.workflow(__import__("uuid").uuid4())


# ----- screenshots ----------------------------------------------------------------------------


def shots_layout(env: Env):  # type: ignore[no-untyped-def]
    from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, copy_folder_name

    i = env.identity
    return CopyLayout(env.root, copy_folder_name(i.gitlab_url, i.project_path, i.base_branch))


def test_the_shots_endpoint_serves_the_manifest_and_the_files_it_names(
    env: Env, db: Session, served
) -> None:  # type: ignore[no-untyped-def]
    from tests.local_copies.test_shot_store import KEY, PNG, write_shots

    server, _, wf = served
    write_shots(shots_layout(env), wf.workflow_id, 2)
    status, _, body = fetch(server, f"/api/workflows/{wf.workflow_id}/shots?iteration=2")
    data = json.loads(body)
    assert status == 200 and data["status"] == "done" and data["iteration"] == 2
    assert data["entries"][0]["route"] == "/about" and data["entries"][0]["changed_ratio"] == 0.25
    version_id = data["version_id"]
    name = f"{KEY}-375x812-diff.png"
    status, headers, body = fetch(server, f"/shots/{version_id}/2/{name}")
    assert status == 200 and body == PNG and headers["Content-Type"] == "image/png"
    status, _, _ = fetch(server, f"/shots/{version_id}/1/{name}")  # iteration 1 has none
    assert status == 404
    status, _, _ = fetch(
        server, f"/shots/{version_id}/2/{KEY}-1280x800-diff.png"
    )  # not in manifest
    assert status == 404


def test_an_iteration_without_a_manifest_reports_pending_or_the_recorded_failure(
    env: Env, db: Session, served
) -> None:  # type: ignore[no-untyped-def]
    server, service, wf = served
    status, _, body = fetch(server, f"/api/workflows/{wf.workflow_id}/shots?iteration=1")
    pending = json.loads(body)
    assert status == 200 and pending["status"] == "pending" and pending["entries"] == []
    service.record_shots(wf.workflow_id, 1, {"status": "failed", "reason": "installing failed"})
    status, _, body = fetch(server, f"/api/workflows/{wf.workflow_id}/shots?iteration=1")
    failed = json.loads(body)
    assert failed["status"] == "failed" and failed["reason"] == "installing failed"


def test_shots_for_a_workflow_without_a_version_are_a_404(env: Env, db: Session, served) -> None:  # type: ignore[no-untyped-def]
    server, _, _ = served
    other = make_workflow(db)
    status, _, _ = fetch(server, f"/api/workflows/{other.workflow_id}/shots?iteration=1")
    assert status == 404


def test_two_versions_show_the_last_iteration_of_each(env: Env, db: Session, served) -> None:  # type: ignore[no-untyped-def]
    from tests.local_copies.test_shot_store import write_shots

    server, service, first = served
    write_shots(shots_layout(env), first.workflow_id, 2)
    other = make_workflow(db)
    service.prepare(other.workflow_id, env.identity, env.gitlab)
    sha = env.push_commit("ai-factory/US-002-d", "d.py", "d = 4\n")
    service.sync_iteration(
        other.workflow_id,
        env.run(1, sha, env.remote_sha("main"), branch="ai-factory/US-002-d", story_id="US-002"),
        env.gitlab,
    )
    service.close()
    write_shots(shots_layout(env), other.workflow_id, 1)
    (copy,) = service.list_copies()
    versions = {v.workflow_id: v.version_id for v in service.list_versions(copy.copy_id)}
    a, b = versions[first.workflow_id], versions[other.workflow_id]
    status, _, body = fetch(server, f"/api/versions/{a}/compare/{b}/shots")
    data = json.loads(body)
    assert status == 200
    assert data["older"]["iteration"] == 2 and data["newer"]["iteration"] == 1
    assert data["older"]["version_id"] == str(a) and data["newer"]["version_id"] == str(b)
    assert data["older"]["entries"][0]["route"] == "/about"


# ----- the running app panel ----------------------------------------------------------------


def test_the_app_panel_shows_the_state_the_url_and_changes_the_etag(env: Env, db: Session) -> None:
    service, wf, _ = seeded(env, db)
    state: dict[str, Any] = {"value": None}

    @contextmanager
    def session() -> Iterator[Session]:
        try:
            yield db
        finally:
            db.rollback()

    diffs = LocalCopyDiffs(
        session,
        LocalCopyConfig(enabled=True, root=env.root),
        host=HOST,
        gitlab_for=lambda _c: env.gitlab,
    )
    backend = LocalCopyViewerBackend(
        session, diffs, host=HOST, app_status=lambda workflow_id: state["value"]
    )
    quiet = backend.workflow(wf.workflow_id)
    assert quiet["app"] is None and "running app is not running" in quiet["panels"]["app"]
    before = backend.etag(wf.workflow_id)

    state["value"] = {"state": "RUNNING", "url": "http://127.0.0.1:45678/", "reason": None}
    running = backend.workflow(wf.workflow_id)
    assert running["app"] == state["value"]
    assert running["etag"] == backend.etag(wf.workflow_id) != before

    # what the status carries is scrubbed, and unknown keys are dropped
    state["value"] = {"state": "FAILED", "url": None, "reason": f"token {SECRET}", "extra": 1}
    failed = backend.workflow(wf.workflow_id)
    assert SECRET not in json.dumps(failed) and "extra" not in failed["app"]
    assert failed["etag"] != running["etag"]

    def boom(workflow_id: Any) -> Any:
        raise RuntimeError("never shown")

    broken = LocalCopyViewerBackend(session, diffs, host=HOST, app_status=boom)
    assert broken.workflow(wf.workflow_id)["app"] is None
