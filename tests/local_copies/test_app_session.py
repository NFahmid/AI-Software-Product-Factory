"""The running app of a local copy (``AppSession``) with a fake runner: states, install rules,
restart on a manifest change, limits, teardown, and the check of the copy afterwards."""

from __future__ import annotations

import http.server
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtaf_factory.orchestrator.local_copies import app_session as module
from gtaf_factory.orchestrator.local_copies.app_session import (
    INSTALL_STATE_FILE,
    AppSession,
    SessionState,
    changed_manifests,
    http_probe,
    last_stat,
    manifest_hash,
)
from gtaf_factory.sandbox.docker_runner import DetachedHandle, GatewayHandle
from gtaf_factory.sandbox.errors import SandboxFailureCategory, docker_failure, policy_violation
from gtaf_factory.sandbox.models import IntegrityFinding, IntegrityReport, IntegritySeverity
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.config import PreviewConfig


class FakeRunner:
    def __init__(self) -> None:
        self.policy = SimpleNamespace(
            effective_timeout_ceiling=600,
            preview_session_max_seconds=100,
            preview_session_idle_seconds=60,
        )
        self.calls: list[tuple[str, Any]] = []
        self.install_exit = 0
        self.running = True
        self.logs: dict[str, str] = {}
        self.removable = True
        self.start_error: Exception | None = None
        self.installs = 0
        self.apps = 0

    def run(self, spec, *, context="validation"):  # type: ignore[no-untyped-def]
        self.calls.append(("run", (spec, context)))
        self.installs += 1
        return SimpleNamespace(exit_code=self.install_exit, stdout="", stderr="npm ERR! boom")

    def start_detached(self, spec):  # type: ignore[no-untyped-def]
        if self.start_error is not None:
            raise self.start_error
        self.apps += 1
        self.calls.append(("start_detached", spec))
        self.running = True
        return DetachedHandle(
            name=f"ai-factory-app-{self.apps}",
            workflow_id=spec.workflow_id,
            run_id=spec.run_id,
            copy_id="proj--main-0a1b2c3d",
            image=spec.image,
            network="ai-factory-preview-serve-net",
            started_at=None,  # type: ignore[arg-type]
            max_seconds=100,
        )

    def start_gateway(self, app, *, target_port):  # type: ignore[no-untyped-def]
        self.calls.append(("start_gateway", (app.name, target_port)))
        return GatewayHandle(name=f"{app.name}-gw", workflow_id=app.workflow_id, host_port=45678)

    def stop_container(self, workflow_id, name):  # type: ignore[no-untyped-def]
        self.calls.append(("stop_container", name))
        return self.removable

    def is_running(self, name):  # type: ignore[no-untyped-def]
        return self.running

    def container_logs(self, name, max_bytes=0):  # type: ignore[no-untyped-def]
        return self.logs.get(name, "")

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    folder = tmp_path / "copy" / "repo"
    (folder / ".git").mkdir(parents=True)
    (folder / "package.json").write_text('{"name":"x"}')
    (folder / "package-lock.json").write_text("{}")
    (tmp_path / "copy" / ".private").mkdir()
    return folder


def make(
    repo: Path, runner: FakeRunner | None = None, *, probe: Any = None, **kw: Any
) -> tuple[AppSession, FakeRunner, Clock]:
    runner = runner or FakeRunner()
    clock = Clock()
    session = AppSession(
        runner=runner,
        image="ai-factory-preview:0.2.0",
        config=kw.pop("config", PreviewConfig()),
        repo=repo,
        state_dir=repo.parent / ".private",
        workflow_id="wf-1",
        probe=probe or (lambda url: True),
        clock=clock,
        sleep=clock.sleep,
        start_timeout=kw.pop("start_timeout", 30),
        poll_seconds=0.05,
        **kw,
    )
    return session, runner, clock


def settled(session: AppSession, state: SessionState, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if session.status.state is state:
            return
        time.sleep(0.01)
    raise AssertionError(f"still {session.status.state}")


# ----- start ----------------------------------------------------------------------------------


def test_the_first_start_installs_then_runs_and_reports_the_url(repo: Path) -> None:
    session, runner, _ = make(repo)
    states: list[SessionState] = []
    session.on_change = lambda status: states.append(status.state)
    status = session.start()
    assert status.state is SessionState.RUNNING and status.url == "http://127.0.0.1:45678/"
    assert states == [SessionState.INSTALLING, SessionState.STARTING, SessionState.RUNNING]
    assert runner.ops() == ["run", "start_detached", "start_gateway"]
    install_spec, context = runner.calls[0][1]
    assert context == "preview_session"
    assert install_spec.command == PreviewConfig().install_argv
    assert install_spec.network_mode is NetworkMode.PROXY
    assert install_spec.timeout_seconds == 600  # capped at the runner's ceiling
    app_spec = runner.calls[1][1]
    assert (
        app_spec.command == PreviewConfig().start_argv and app_spec.network_mode is NetworkMode.NONE
    )
    assert (
        app_spec.env["WATCHPACK_POLLING"] == "true"
        and app_spec.env["CHOKIDAR_USEPOLLING"] == "true"
    )
    assert app_spec.env["PORT"] == "3000" and app_spec.secret_env == {}
    assert runner.calls[2][1] == ("ai-factory-app-1", 3000)
    record = json.loads((repo.parent / ".private" / INSTALL_STATE_FILE).read_text())
    assert record["manifests"] == manifest_hash(repo)
    session.stop()


def test_the_project_environment_and_proxy_network_are_passed_on(repo: Path) -> None:
    config = PreviewConfig(env={"API_URL": "http://api.test"}, render_network="proxy", port=4000)
    session, runner, _ = make(repo, config=config)
    session.start()
    spec = runner.calls[1][1]
    assert spec.env["API_URL"] == "http://api.test" and spec.env["PORT"] == "4000"
    assert spec.network_mode is NetworkMode.PROXY
    assert runner.calls[2][1][1] == 4000
    session.stop()


def test_install_is_skipped_when_node_modules_exist_and_the_manifests_are_unchanged(
    repo: Path,
) -> None:
    (repo / "node_modules").mkdir()
    (repo.parent / ".private" / INSTALL_STATE_FILE).write_text(
        json.dumps({"manifests": manifest_hash(repo)})
    )
    session, runner, _ = make(repo)
    assert session.start().state is SessionState.RUNNING
    assert runner.ops() == ["start_detached", "start_gateway"]
    session.stop()


def test_a_changed_manifest_or_missing_record_reinstalls(repo: Path) -> None:
    (repo / "node_modules").mkdir()
    (repo.parent / ".private" / INSTALL_STATE_FILE).write_text(json.dumps({"manifests": "old"}))
    session, runner, _ = make(repo)
    session.start()
    assert runner.installs == 1
    session.stop()


def test_a_failed_install_is_a_status_and_starts_nothing(repo: Path) -> None:
    runner = FakeRunner()
    runner.install_exit = 1
    session, _, _ = make(repo, runner)
    status = session.start()
    assert status.state is SessionState.FAILED
    assert (
        "installing the dependencies failed" in status.reason and "npm ERR! boom" in status.reason
    )
    assert "start_detached" not in runner.ops()
    assert "App could not run" in status.line()


def test_a_runner_error_is_a_failed_status_not_an_exception(repo: Path) -> None:
    runner = FakeRunner()
    runner.start_error = policy_violation("serve network does not exist")
    session, _, _ = make(repo, runner)
    status = session.start()
    assert status.state is SessionState.FAILED and "serve network" in status.reason
    runner.start_error = docker_failure("daemon gone")
    assert session.start().state is SessionState.FAILED


def test_a_page_that_never_answers_fails_with_the_servers_output(repo: Path) -> None:
    runner = FakeRunner()
    runner.logs["ai-factory-app-1"] = "Error: Cannot find module 'next'"
    session, _, _ = make(repo, runner, probe=lambda url: False, start_timeout=3)
    status = session.start()
    assert status.state is SessionState.FAILED
    assert "did not answer within 3 s" in status.reason and "Cannot find module" in status.reason
    assert runner.ops()[-2:] == ["stop_container", "stop_container"]  # gateway, then app


def test_a_server_that_exits_before_answering_fails_at_once(repo: Path) -> None:
    runner = FakeRunner()
    runner.logs["ai-factory-app-1"] = "SyntaxError: bad config"
    session, _, clock = make(repo, runner, probe=lambda url: False)

    def die(name: str) -> bool:
        return False

    runner.is_running = die  # type: ignore[method-assign]
    status = session.start()
    assert status.state is SessionState.FAILED and "exited before it answered" in status.reason
    assert "SyntaxError" in status.reason and clock.now < 110


def test_a_second_start_while_running_does_nothing(repo: Path) -> None:
    session, runner, _ = make(repo)
    session.start()
    session.start()
    assert runner.apps == 1
    session.stop()


# ----- while it runs --------------------------------------------------------------------------


def test_an_ordinary_commit_leaves_the_session_alone(repo: Path) -> None:
    session, runner, _ = make(repo)
    session.start()
    session.on_commit(["app/page.tsx", "src/package.json"])  # not at the root
    time.sleep(0.2)
    assert runner.apps == 1 and runner.installs == 1
    session.stop()


def test_a_dependency_change_reinstalls_and_restarts(repo: Path) -> None:
    session, runner, _ = make(repo)
    session.start()
    (repo / "package.json").write_text('{"name":"x","dependencies":{"left-pad":"1"}}')
    session.on_commit(["package.json"])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not (runner.apps == 2 and session.status.active):
        time.sleep(0.01)
    settled(session, SessionState.RUNNING)
    assert runner.installs == 2 and runner.apps == 2
    ops = runner.ops()
    assert ops[3:5] == ["stop_container", "stop_container"]  # the old pair is gone first
    session.stop()


def test_the_time_limit_stops_the_session(repo: Path) -> None:
    session, runner, clock = make(repo)
    session.start()
    assert session.watchdog_step() is False
    clock.now += 101
    assert session.watchdog_step() is True
    assert session.status.state is SessionState.STOPPED and "time limit" in session.status.reason
    assert runner.ops()[-2:] == ["stop_container", "stop_container"]


def test_an_idle_session_stops_and_a_used_one_does_not(repo: Path) -> None:
    session, runner, clock = make(repo)
    session.start()
    session._max_seconds = 100_000  # only the idle rule is under test here
    gateway = "ai-factory-app-1-gw"
    runner.logs[gateway] = "STAT 1 3 0"
    assert session.watchdog_step() is False  # first sight of the counter
    clock.now += 59
    assert session.watchdog_step() is False
    runner.logs[gateway] = "STAT 2 4 0"  # a new connection: activity
    clock.now += 59
    assert session.watchdog_step() is False
    runner.logs[gateway] = "STAT 3 4 1"  # nothing new, but a connection is open (a live tab)
    clock.now += 600
    assert session.watchdog_step() is False
    runner.logs[gateway] = "STAT 4 4 0"
    assert session.watchdog_step() is False  # the clock for idleness restarts here
    clock.now += 61
    assert session.watchdog_step() is True
    assert "nobody used the app" in session.status.reason
    assert session.status.state is SessionState.STOPPED


def test_an_app_that_fills_the_disk_is_stopped(repo: Path) -> None:
    session, runner, clock = make(repo, growth_limit_bytes=1000)
    session.start()
    session._max_seconds = 100_000
    runner.logs["ai-factory-app-1-gw"] = "STAT 1 1 1"  # in use: only the disk rule is under test
    assert session.watchdog_step() is False
    (repo / "cache.bin").write_bytes(b"x" * 5000)
    clock.now += 10
    assert session.watchdog_step() is False  # the size is looked at once a minute
    clock.now += 60
    assert session.watchdog_step() is True
    assert (
        session.status.state is SessionState.STOPPED and "wrote more than" in session.status.reason
    )
    assert runner.ops()[-2:] == ["stop_container", "stop_container"]


def test_a_dev_server_that_dies_while_running_is_reported(repo: Path) -> None:
    session, runner, _ = make(repo)
    session.start()
    runner.running = False
    runner.logs["ai-factory-app-1"] = "FATAL ERROR: out of memory"
    assert session.watchdog_step() is True
    assert session.status.state is SessionState.FAILED and "out of memory" in session.status.reason


def test_the_watchdog_thread_ends_the_session(repo: Path) -> None:
    session, runner, clock = make(repo)
    session.start()
    clock.now += 500
    settled(session, SessionState.STOPPED)
    assert "time limit" in session.status.reason


# ----- stop -----------------------------------------------------------------------------------


def test_stop_removes_the_gateway_then_the_app(repo: Path) -> None:
    session, runner, _ = make(repo)
    session.start()
    status = session.stop("done")
    assert status.state is SessionState.STOPPED and status.reason == "done"
    assert [c for c in runner.calls if c[0] == "stop_container"] == [
        ("stop_container", "ai-factory-app-1-gw"),
        ("stop_container", "ai-factory-app-1"),
    ]
    assert "App stopped (done)" == status.line()
    assert session.stop().state is SessionState.STOPPED  # again: nothing to do


def test_stop_without_a_start_is_harmless(repo: Path) -> None:
    session, runner, _ = make(repo)
    assert session.stop().state is SessionState.STOPPED and runner.calls == []


def test_a_container_that_cannot_be_removed_is_said_so(repo: Path) -> None:
    runner = FakeRunner()
    session, _, _ = make(repo, runner)
    session.start()
    runner.removable = False
    status = session.stop()
    assert "could not remove" in status.reason and "ai-factory-app-1" in status.reason


def test_stop_survives_a_runner_that_raises(repo: Path) -> None:
    runner = FakeRunner()
    session, _, _ = make(repo, runner)
    session.start()

    def boom(workflow_id: str, name: str) -> bool:
        raise docker_failure("daemon gone")

    runner.stop_container = boom  # type: ignore[method-assign]
    assert session.stop().state is SessionState.STOPPED


# ----- the copy afterwards --------------------------------------------------------------------


def report(*findings: tuple[IntegritySeverity, str, str]) -> IntegrityReport:
    return IntegrityReport(
        findings=[IntegrityFinding(severity=s, path=p, reason=r) for s, p, r in findings]
    )


def test_an_unsafe_leftover_quarantines_the_copy(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quarantined: list[str] = []
    session, _, _ = make(repo, on_quarantine=quarantined.append)
    session.start()
    high = (IntegritySeverity.HIGH, "node_modules/x", "symlink points outside the workspace")
    medium = (IntegritySeverity.MEDIUM, "big.bin", "file is 999999999 bytes")
    monkeypatch.setattr(module, "check_workspace", lambda *a, **k: report(high, medium))
    status = session.stop()
    assert len(quarantined) == 1 and "node_modules/x" in quarantined[0]
    assert "big.bin" not in quarantined[0]
    assert "copy quarantined" in status.reason


def test_findings_inside_git_are_not_the_servers_doing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    quarantined: list[str] = []
    session, _, _ = make(repo, on_quarantine=quarantined.append)
    session.start()
    git = (IntegritySeverity.HIGH, ".git/config", ".git/config was modified")
    monkeypatch.setattr(module, "check_workspace", lambda *a, **k: report(git))
    assert session.stop().reason is None and quarantined == []
    session2, _, _ = make(repo, on_quarantine=quarantined.append)
    session2.start()
    replaced = (IntegritySeverity.HIGH, ".git", ".git was replaced by a file or symlink")
    monkeypatch.setattr(module, "check_workspace", lambda *a, **k: report(replaced))
    session2.stop()
    assert len(quarantined) == 1  # the folder itself replaced is the server's doing


def test_a_clean_copy_is_not_quarantined(repo: Path) -> None:
    quarantined: list[str] = []
    session, _, _ = make(repo, on_quarantine=quarantined.append)
    session.start()
    (repo / "app.tsx").write_text("x")  # an ordinary file the server (or a person) wrote
    assert session.stop().reason is None and quarantined == []


def test_the_install_scratch_folder_is_excluded_from_git_status(repo: Path) -> None:
    session, _, _ = make(repo)
    session.start()
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert ".ai-factory-preview/" in exclude.splitlines()
    session.stop()
    session3, _, _ = make(repo)
    session3.start()
    assert (repo / ".git" / "info" / "exclude").read_text().count(".ai-factory-preview/") == 1
    session3.stop()


# ----- helpers --------------------------------------------------------------------------------


def test_manifest_changes_are_recognised_at_the_repo_root_only() -> None:
    assert changed_manifests(["package.json"]) and changed_manifests(["/pnpm-lock.yaml"])
    assert changed_manifests(["a.ts", "yarn.lock"]) and changed_manifests(["package-lock.json"])
    assert not changed_manifests(["src/package.json", "app/page.tsx", "package.json.bak"])
    assert not changed_manifests([])


def test_the_manifest_hash_follows_the_files(repo: Path) -> None:
    first = manifest_hash(repo)
    assert first == manifest_hash(repo)
    (repo / "package-lock.json").write_text('{"lockfileVersion":3}')
    assert manifest_hash(repo) != first


def test_the_last_gateway_stat_line_is_read() -> None:
    log = "STAT 1 2 0\nnoise\nSTAT 5 9 3\nSTAT broken\n"
    assert last_stat(log) == (9, 3) or last_stat(log) is None
    assert last_stat("STAT 5 9 3\n") == (9, 3)
    assert last_stat("hello\n") is None and last_stat("") is None
    assert last_stat("STAT 1 x y\n") is None


def test_the_probe_counts_any_http_answer_as_up() -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(500 if self.path == "/boom" else 200)
            self.end_headers()
            self.wfile.write(b"x")

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        assert http_probe(f"http://127.0.0.1:{port}/") is True
        assert http_probe(f"http://127.0.0.1:{port}/boom") is True
    finally:
        server.shutdown()
        server.server_close()
    assert http_probe(f"http://127.0.0.1:{port}/", timeout=0.5) is False


def test_the_status_line_for_each_state() -> None:
    from gtaf_factory.orchestrator.local_copies.app_session import SessionStatus

    assert SessionStatus(SessionState.RUNNING, url="http://127.0.0.1:1/").line().endswith(":1/")
    assert "installing" in SessionStatus(SessionState.INSTALLING).line()
    assert "starting" in SessionStatus(SessionState.STARTING).line()
    assert SessionStatus(SessionState.STOPPED).line() == "App stopped"
    assert SessionStatus(SessionState.FAILED, reason="line1\nline2").line().endswith("line1")
    assert SandboxFailureCategory.DOCKER_FAILURE  # the error categories stay importable
