"""The viewer's HTTP server: loopback, token, Host and Origin checks, read only (NFR-LC-7)."""

from __future__ import annotations

import http.client
import json
import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.factory_common.review_viewer.backend import BadRequest, NotFound
from gtaf_factory.factory_common.review_viewer.server import (
    SECURITY_HEADERS,
    STATIC_FILES,
    ViewerServer,
)

WF = uuid.UUID("0b7e4d52-9c1a-4a7e-8f3d-1c2b3a4d5e6f")
V1 = uuid.UUID("11111111-1111-4111-8111-111111111111")
V2 = uuid.UUID("22222222-2222-4222-8222-222222222222")
TOKEN = "t0ken-for-tests-0123456789abcdef"
SHOT_NAME = "0123456789abcdef-375x812-after.png"
PNG = bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10]) + b"fake"


class FakeBackend:
    """Read-only data; records what the server asked for."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.etag_value = "e1"
        self.explode = False

    def etag(self, workflow_id: uuid.UUID) -> str:
        self.calls.append(("etag", workflow_id))
        if workflow_id != WF:
            raise NotFound("no such workflow")
        return self.etag_value

    def workflow(self, workflow_id: uuid.UUID) -> dict[str, Any]:
        self.calls.append(("workflow", workflow_id))
        if self.explode:
            raise RuntimeError("secret internal detail /srv/app/x.py line 12")
        if workflow_id != WF:
            raise NotFound("no such workflow")
        return {"workflow": {"id": str(WF)}, "etag": self.etag_value}

    def files(self, workflow_id: uuid.UUID, iteration: int, against: str) -> dict[str, Any]:
        self.calls.append(("files", workflow_id, iteration, against))
        if against not in ("base", "previous"):
            raise BadRequest("against must be 'base' or 'previous'")
        return {"files": [{"path": "a.py"}], "source": "local"}

    def file_diff(
        self,
        workflow_id: uuid.UUID,
        iteration: int,
        against: str,
        path: str,
        offset: int,
        limit: int,
    ) -> dict[str, Any]:
        self.calls.append(("diff", workflow_id, iteration, against, path, offset, limit))
        if path != "a.py":
            raise NotFound("that file is not among the changed files")
        return {"path": path, "rows": [], "total": 0, "next_offset": None}

    def compare_files(self, version_id: uuid.UUID, other_id: uuid.UUID) -> dict[str, Any]:
        self.calls.append(("cfiles", version_id, other_id))
        return {"files": [], "source": "local"}

    def compare_diff(
        self, version_id: uuid.UUID, other_id: uuid.UUID, path: str, offset: int, limit: int
    ) -> dict[str, Any]:
        self.calls.append(("cdiff", version_id, other_id, path, offset, limit))
        return {"path": path, "rows": [], "total": 0, "next_offset": None}

    def shots(self, workflow_id: uuid.UUID, iteration: int) -> dict[str, Any]:
        self.calls.append(("shots", workflow_id, iteration))
        return {"status": "done", "iteration": iteration, "entries": [], "version_id": str(V1)}

    def compare_shots(self, version_id: uuid.UUID, other_id: uuid.UUID) -> dict[str, Any]:
        self.calls.append(("cshots", version_id, other_id))
        return {"older": {"entries": []}, "newer": {"entries": []}}

    def shot_file(self, version_id: uuid.UUID, iteration: int, name: str) -> bytes:
        self.calls.append(("shot", version_id, iteration, name))
        if name != SHOT_NAME:
            raise NotFound("no such screenshot")
        return PNG


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def viewer(backend: FakeBackend) -> Iterator[ViewerServer]:
    server = ViewerServer(backend, token=TOKEN)
    server.start()
    yield server
    server.stop()


def request(
    viewer: ViewerServer,
    method: str,
    path: str,
    *,
    cookie: bool = True,
    headers: dict[str, str] | None = None,
    host: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", viewer.port, timeout=10)
    try:
        sent = dict(headers or {})
        sent["Host"] = host if host is not None else f"127.0.0.1:{viewer.port}"
        if cookie:
            sent["Cookie"] = f"factory_viewer={TOKEN}"
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in sent.items():
            conn.putheader(name, value)
        conn.endheaders()
        response = conn.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        conn.close()


def get(viewer: ViewerServer, path: str, **kw: Any) -> tuple[int, dict[str, str], bytes]:
    return request(viewer, "GET", path, **kw)


def assert_hardened(headers: dict[str, str]) -> None:
    for name, value in SECURITY_HEADERS.items():
        assert headers.get(name.lower()) == value, name
    policy = headers["content-security-policy"]
    assert "default-src 'none'" in policy and "script-src 'self'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert headers["x-content-type-options"] == "nosniff"


# ----- where it listens -----------------------------------------------------------------------


def test_it_binds_loopback_only_on_an_os_chosen_port(viewer: ViewerServer) -> None:
    host, port = viewer._httpd.server_address[:2]  # noqa: SLF001
    assert host == "127.0.0.1" and port == viewer.port and port > 0
    assert viewer.base_url == f"http://127.0.0.1:{port}"


def test_it_refuses_any_other_interface() -> None:
    for host in ("0.0.0.0", "localhost", "::", "192.168.1.10"):
        with pytest.raises(ValueError):
            ViewerServer(FakeBackend(), host=host)


def test_stopping_frees_the_port_and_the_server_can_be_stopped_twice(backend: FakeBackend) -> None:
    server = ViewerServer(backend)
    server.start()
    port = server.port
    server.stop()
    server.stop()
    with pytest.raises(OSError):
        http.client.HTTPConnection("127.0.0.1", port, timeout=2).request("GET", "/")
    assert not server.running


def test_a_missing_page_stops_it_from_starting(backend: FakeBackend, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        ViewerServer(backend, static_dir=tmp_path).start()


def test_two_servers_get_different_tokens_and_ports(backend: FakeBackend) -> None:
    first, second = ViewerServer(backend), ViewerServer(backend)
    first.start()
    second.start()
    try:
        assert first.token != second.token and first.port != second.port
        assert len(first.token) >= 40
    finally:
        first.stop()
        second.stop()


# ----- the token ------------------------------------------------------------------------------


def test_without_the_token_everything_is_refused(viewer: ViewerServer) -> None:
    for path in (
        "/",
        f"/w/{WF}",
        f"/api/workflows/{WF}",
        "/static/viewer.js",
        "/static/viewer.css",
    ):
        status, headers, body = get(viewer, path, cookie=False)
        assert status == 401, path
        assert json.loads(body)["error"] == "unauthorized"
        assert_hardened(headers)


def test_a_wrong_token_in_the_cookie_or_the_url_is_refused(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/w/{WF}", cookie=False, headers={"Cookie": "factory_viewer=nope"})
    assert status == 401
    status, _, _ = get(viewer, f"/w/{WF}?token=nope", cookie=False)
    assert status == 401
    status, _, _ = get(viewer, f"/w/{WF}", cookie=False, headers={"Cookie": "other=" + TOKEN})
    assert status == 401
    status, _, _ = get(viewer, f"/w/{WF}", cookie=False, headers={"Cookie": "\x01;;=="})
    assert status == 401


def test_the_token_in_the_url_becomes_a_strict_cookie_and_leaves_the_address_bar(
    viewer: ViewerServer,
) -> None:
    status, headers, _ = get(viewer, f"/w/{WF}?token={TOKEN}&x=1", cookie=False)
    assert status == 302
    assert headers["location"] == f"/w/{WF}?x=1"
    assert TOKEN not in headers["location"]
    cookie = headers["set-cookie"]
    assert cookie.startswith(f"factory_viewer={TOKEN}")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
    assert_hardened(headers)


def test_the_url_token_works_for_pages_but_never_for_the_api(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/api/workflows/{WF}?token={TOKEN}", cookie=False)
    assert status == 401
    status, _, _ = get(viewer, f"/static/viewer.js?token={TOKEN}", cookie=False)
    assert status == 401


def test_the_links_the_server_hands_out_carry_the_token(viewer: ViewerServer) -> None:
    assert viewer.url_for(WF) == f"{viewer.base_url}/w/{WF}?token={TOKEN}"
    assert viewer.compare_url(V1, V2) == f"{viewer.base_url}/compare/{V1}/{V2}?token={TOKEN}"


# ----- the Host and Origin checks -------------------------------------------------------------


def test_a_foreign_host_header_is_refused_even_with_the_token(viewer: ViewerServer) -> None:
    for host in (
        "evil.example",
        f"evil.example:{viewer.port}",
        f"127.0.0.1:{viewer.port + 1}",
        "",
        "127.0.0.1",
    ):
        status, headers, _ = get(viewer, f"/api/workflows/{WF}", host=host)
        assert status == 421, host
        assert_hardened(headers)


def test_localhost_with_the_right_port_is_accepted(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/api/workflows/{WF}", host=f"localhost:{viewer.port}")
    assert status == 200
    status, _, _ = get(viewer, f"/api/workflows/{WF}", host=f"LOCALHOST:{viewer.port}")
    assert status == 200


def test_a_cross_site_origin_on_the_api_is_refused(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/api/workflows/{WF}", headers={"Origin": "https://evil.example"})
    assert status == 403
    status, _, _ = get(
        viewer, f"/api/workflows/{WF}", headers={"Origin": f"http://127.0.0.1:{viewer.port}"}
    )
    assert status == 200


# ----- read only ------------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
def test_only_get_and_head_exist(viewer: ViewerServer, backend: FakeBackend, method: str) -> None:
    for cookie in (True, False):
        status, headers, _ = request(viewer, method, f"/api/workflows/{WF}", cookie=cookie)
        assert status == 405
        assert headers["allow"] == "GET, HEAD"
        assert_hardened(headers)
    assert backend.calls == []  # nothing reached the backend


def test_head_answers_without_a_body(viewer: ViewerServer) -> None:
    status, headers, body = request(viewer, "HEAD", "/static/viewer.css")
    assert status == 200 and body == b"" and int(headers["content-length"]) > 0


def test_a_wrong_method_on_a_foreign_host_is_misdirected(viewer: ViewerServer) -> None:
    status, _, _ = request(viewer, "POST", "/", host="evil.example")
    assert status == 421


# ----- static files ---------------------------------------------------------------------------


def test_the_page_and_its_two_assets_are_served_with_the_right_types(viewer: ViewerServer) -> None:
    status, headers, body = get(viewer, f"/w/{WF}")
    assert status == 200 and headers["content-type"].startswith("text/html")
    assert b"/static/viewer.js" in body and b"<script>" not in body and b"style=" not in body
    for name, (_, content_type) in STATIC_FILES.items():
        status, headers, body = get(viewer, f"/static/{name}")
        assert status == 200 and headers["content-type"] == content_type and body
        assert_hardened(headers)
    status, _, _ = get(viewer, "/")
    assert status == 200
    status, _, _ = get(viewer, f"/compare/{V1}/{V2}")
    assert status == 200


@pytest.mark.parametrize(
    "path",
    [
        "/static/other.js",
        "/static/index.html",
        "/static/../server.py",
        "/static/%2e%2e/server.py",
        "/static/..%2fserver.py",
        "/static/%2E%2E%2F%2E%2E%2Fpyproject.toml",
        "/static/viewer.js/",
        "/static/",
        "/static",
        "/static/viewer.js%00.png",
        "/..",
        "/%2e%2e/%2e%2e/etc/passwd",
        "/api/../static/viewer.js/x",
        "/api",
        "/api/",
        "/api/workflows",
        "/nope",
        "/w/not-a-uuid",
        "/w/" + "1" * 40,
    ],
)
def test_traversal_and_unknown_paths_are_never_a_file(viewer: ViewerServer, path: str) -> None:
    status, headers, body = get(viewer, path)
    assert status in (400, 401, 404), (path, status)
    assert_hardened(headers)
    assert b"def " not in body and b"[project]" not in body


# ----- the API --------------------------------------------------------------------------------


def test_the_workflow_summary_carries_an_etag_and_a_second_poll_is_a_304(
    viewer: ViewerServer, backend: FakeBackend
) -> None:
    status, headers, body = get(viewer, f"/api/workflows/{WF}")
    assert status == 200 and json.loads(body)["workflow"]["id"] == str(WF)
    assert headers["etag"] == '"e1"'
    assert headers["content-type"].startswith("application/json")
    before = len(backend.calls)
    status, headers, body = get(viewer, f"/api/workflows/{WF}", headers={"If-None-Match": '"e1"'})
    assert status == 304 and body == b"" and headers["etag"] == '"e1"'
    assert backend.calls[before:] == [("etag", WF)]  # the summary was not rebuilt
    assert_hardened(headers)
    backend.etag_value = "e2"  # something changed
    status, headers, _ = get(viewer, f"/api/workflows/{WF}", headers={"If-None-Match": '"e1"'})
    assert status == 200 and headers["etag"] == '"e2"'


def test_files_and_diff_requests_are_parsed_and_passed_on(
    viewer: ViewerServer, backend: FakeBackend
) -> None:
    status, _, body = get(viewer, f"/api/workflows/{WF}/files?iteration=2&against=previous")
    assert status == 200 and json.loads(body)["files"][0]["path"] == "a.py"
    assert ("files", WF, 2, "previous") in backend.calls
    status, _, _ = get(viewer, f"/api/workflows/{WF}/files?iteration=1")
    assert status == 200 and ("files", WF, 1, "base") in backend.calls  # base is the default
    status, _, _ = get(viewer, f"/api/workflows/{WF}/diff?iteration=1&path=a.py&offset=5&limit=7")
    assert status == 200 and ("diff", WF, 1, "base", "a.py", 5, 7) in backend.calls
    status, _, _ = get(viewer, f"/api/workflows/{WF}/diff?iteration=1&path=a%2Fb%20c.py")
    assert status == 404 and ("diff", WF, 1, "base", "a/b c.py", 0, 500) in backend.calls
    status, _, _ = get(viewer, f"/api/versions/{V1}/compare/{V2}/files")
    assert status == 200 and ("cfiles", V1, V2) in backend.calls
    status, _, _ = get(viewer, f"/api/versions/{V1}/compare/{V2}/diff?path=x.py")
    assert status == 200 and ("cdiff", V1, V2, "x.py", 0, 500) in backend.calls


def test_a_diff_for_a_file_that_is_not_in_the_change_list_is_a_404(viewer: ViewerServer) -> None:
    for path in ("secret.py", "..%2F..%2Fetc%2Fpasswd", "%2Fetc%2Fpasswd"):
        status, _, body = get(viewer, f"/api/workflows/{WF}/diff?iteration=1&path={path}")
        assert status == 404 and json.loads(body)["error"] == "not_found"


def test_bad_requests_are_a_400_with_a_short_message(viewer: ViewerServer) -> None:
    for query in ("iteration=abc", "", "iteration=1&against=sideways"):
        status, headers, body = get(viewer, f"/api/workflows/{WF}/files?{query}")
        assert status == 400, query
        assert json.loads(body)["error"] == "bad_request"
        assert_hardened(headers)
    status, _, _ = get(viewer, f"/api/workflows/{WF}/diff?iteration=1")
    assert status == 400  # the path is required
    status, _, _ = get(viewer, f"/api/workflows/{WF}/diff?iteration=1&path=a.py&offset=x")
    assert status == 400


def test_unknown_ids_are_a_404(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/api/workflows/{uuid.uuid4()}")
    assert status == 404
    status, _, _ = get(viewer, "/api/workflows/not-a-uuid")
    assert status == 404


def test_a_backend_failure_never_shows_a_traceback_or_internal_detail(
    viewer: ViewerServer, backend: FakeBackend
) -> None:
    backend.explode = True
    backend.etag_value = "boom"
    status, headers, body = get(viewer, f"/api/workflows/{WF}")
    assert status == 500
    text = body.decode()
    assert json.loads(text)["error"] == "internal"
    assert (
        "secret internal detail" not in text and "Traceback" not in text and "/srv/app" not in text
    )
    assert_hardened(headers)


def test_responses_are_never_cacheable(viewer: ViewerServer) -> None:
    for path in (f"/api/workflows/{WF}", "/static/viewer.js", f"/w/{WF}"):
        _, headers, _ = get(viewer, path)
        assert headers["cache-control"] == "no-store"
        assert headers["referrer-policy"] == "no-referrer"


def test_request_logging_never_contains_the_token(
    viewer: ViewerServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="factory.review_viewer")
    get(viewer, f"/w/{WF}?token={TOKEN}", cookie=False)
    get(viewer, f"/api/workflows/{WF}?token={TOKEN}", cookie=False)
    get(viewer, f"/api/workflows/{WF}")
    assert TOKEN not in caplog.text
    assert "viewer:" in caplog.text  # it did log


def test_the_server_serves_several_requests_at_once(viewer: ViewerServer) -> None:
    import threading

    results: list[int] = []

    def worker() -> None:
        results.append(get(viewer, f"/api/workflows/{WF}")[0])

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == [200] * 12


# ----- screenshots ----------------------------------------------------------------------------


def test_a_screenshot_is_served_as_a_png_with_the_hardened_headers(
    viewer: ViewerServer, backend: FakeBackend
) -> None:
    status, headers, body = get(viewer, f"/shots/{V1}/2/{SHOT_NAME}")
    assert status == 200 and body == PNG
    assert headers["content-type"] == "image/png"
    assert_hardened(headers)
    assert ("shot", V1, 2, SHOT_NAME) in backend.calls


def test_a_screenshot_needs_the_token_like_everything_else(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/shots/{V1}/2/{SHOT_NAME}", cookie=False)
    assert status == 401


def test_a_name_the_manifest_does_not_hold_is_a_404(viewer: ViewerServer) -> None:
    status, _, _ = get(viewer, f"/shots/{V1}/2/0123456789abcdef-375x812-before.png")
    assert status == 404


@pytest.mark.parametrize(
    "name",
    [
        "../../etc/passwd",
        "..%2F..%2Fetc%2Fpasswd",
        "0123456789abcdef-375x812-after.PNG",
        "0123456789ABCDEF-375x812-after.png",
        "0123456789abcdef-375x812-after.png.exe",
        "0123456789abcdef-375x812-other.png",
        "manifest.json",
        "0123456789abcdef-375x812-after.png/",
        "..",
    ],
)
def test_names_that_do_not_match_the_pattern_never_reach_the_backend(
    viewer: ViewerServer, backend: FakeBackend, name: str
) -> None:
    status, headers, _ = get(viewer, f"/shots/{V1}/2/{name}")
    assert status == 404
    assert_hardened(headers)
    assert not [c for c in backend.calls if c[0] == "shot"]


def test_the_shots_endpoints_pass_their_arguments_on(
    viewer: ViewerServer, backend: FakeBackend
) -> None:
    status, _, body = get(viewer, f"/api/workflows/{WF}/shots?iteration=3")
    assert status == 200 and json.loads(body)["iteration"] == 3
    assert ("shots", WF, 3) in backend.calls
    status, _, _ = get(viewer, f"/api/workflows/{WF}/shots")
    assert status == 400  # the iteration is required
    status, _, _ = get(viewer, f"/api/versions/{V1}/compare/{V2}/shots")
    assert status == 200 and ("cshots", V1, V2) in backend.calls
