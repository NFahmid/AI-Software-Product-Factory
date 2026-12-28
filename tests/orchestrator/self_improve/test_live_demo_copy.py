"""Demo-copy live run: apply/restore, crash recovery, lock, app start/stop, failure reporting.

Uses real git repositories in tmp_path and a tiny Python HTTP server as "the app". No network, no
model, no database.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from gtaf_factory.orchestrator.self_improve.live import demo_sync
from gtaf_factory.orchestrator.self_improve.live.demo_config import DemoConfig, load_demo_configs
from gtaf_factory.orchestrator.self_improve.live.demo_copy import DemoCopy, DemoCopyError
from gtaf_factory.orchestrator.self_improve.live.runtime import SshRuntime
from gtaf_factory.orchestrator.self_improve.live.service import live_session

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env={**os.environ, **GIT_ENV},
    )  # fmt: skip
    return out.stdout.strip()


def _hashes(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if ".git" in path.relative_to(root).parts or not path.is_file():
            continue
        found[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return found


@pytest.fixture()
def repo(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose HEAD is the base commit; the workflow's head commit sits on another branch."""
    root = tmp_path / "demo"
    (root / "src").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "src" / "page.html").write_text("<h1>old</h1>\n")
    (root / "src" / "remove-me.txt").write_text("bye\n")
    (root / "package.json").write_text('{"name": "demo"}\n')
    (root / "index.html").write_text("<p>home</p>\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-qb", "ai-factory/change")
    (root / "src" / "page.html").write_text("<h1>new</h1>\n")
    (root / "src" / "nested").mkdir()
    (root / "src" / "nested" / "added.js").write_text("export const x = 1;\n")
    (root / "src" / "remove-me.txt").unlink()
    (root / "package.json").write_text('{"name": "demo", "version": "2"}\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "head")
    head = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "main")
    # The operator's own local edit, which must survive untouched.
    (root / "index.html").write_text("<p>home (local edit)</p>\n")
    return root, base, head


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _config(root: Path, port: int, **overrides) -> DemoConfig:
    values = {
        "project": "group/demo",
        "path": str(root),
        "start": [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        "url": f"http://127.0.0.1:{port}",
        "health_path": "/",
        "routes": ["/src/page.html", "/missing.html"],
        "ready_timeout_s": 20,
    }
    values.update(overrides)
    return DemoConfig(**values)


# ----- the sync helper -----------------------------------------------------------------------


def _sync(*args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, demo_sync.__file__, *args], capture_output=True, text=True, check=False
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_apply_then_restore_is_byte_exact(repo, tmp_path) -> None:
    root, base, head = repo
    before = _hashes(root)
    state = tmp_path / "state"
    applied = _sync("apply", "--repo", str(root), "--state", str(state), "--base", base,
                    "--head", head)  # fmt: skip
    assert applied["ok"]
    assert applied["added"] == ["src/nested/added.js"]
    assert sorted(applied["modified"]) == ["package.json", "src/page.html"]
    assert applied["deleted"] == ["src/remove-me.txt"]
    assert applied["dependencies"] == ["package.json"]
    assert (root / "src" / "page.html").read_text() == "<h1>new</h1>\n"
    assert not (root / "src" / "remove-me.txt").exists()
    assert (root / "index.html").read_text() == "<p>home (local edit)</p>\n"
    assert _sync("status", "--state", str(state))["dirty"] is True

    restored = _sync("restore", "--state", str(state))
    assert restored["restored_cleanly"], restored
    assert _hashes(root) == before
    assert not (root / "src" / "nested").exists()  # the folder the change created is gone
    assert _sync("status", "--state", str(state))["dirty"] is False


def test_a_second_apply_is_refused_until_the_first_is_restored(repo, tmp_path) -> None:
    root, base, head = repo
    state = tmp_path / "state"
    args = ("apply", "--repo", str(root), "--state", str(state), "--base", base, "--head", head)
    assert _sync(*args)["ok"]
    second = _sync(*args)
    assert not second["ok"] and "recover" in second["error"]


def test_recover_after_a_crash_restores_exactly(repo, tmp_path) -> None:
    """A run that died mid-check (no restore) is cleaned up by the next run's recover."""
    root, base, head = repo
    before = _hashes(root)
    state = tmp_path / "state"
    _sync("apply", "--repo", str(root), "--state", str(state), "--base", base, "--head", head)
    # ... the process is killed here; a new DemoCopy starts later:
    copy = DemoCopy(_config(root, _free_port()), local_state_root=tmp_path)
    copy.state = str(state)
    result = copy.recover()
    assert result["restored"] and result["restored_cleanly"]
    assert _hashes(root) == before


def test_restore_reports_a_file_changed_behind_its_back(repo, tmp_path) -> None:
    root, base, head = repo
    state = tmp_path / "state"
    _sync("apply", "--repo", str(root), "--state", str(state), "--base", base, "--head", head)
    backup = state / "backup" / "src" / "page.html"
    backup.write_text("tampered\n")  # the backup no longer matches the recorded hash
    restored = _sync("restore", "--state", str(state))
    assert not restored["restored_cleanly"]
    assert any("src/page.html" in m for m in restored["mismatches"])
    assert (state / "manifest.json").exists()  # kept, so a person can look


def test_unsafe_paths_are_refused() -> None:
    for raw in ("../etc/passwd", "/abs", ".git/config", "a/../../b"):
        with pytest.raises(ValueError):
            demo_sync._safe_rel(raw)


def test_lock_is_exclusive_and_owned(tmp_path) -> None:
    state = str(tmp_path / "state")
    assert _sync("lock", "--state", state, "--owner", "a")["ok"]
    busy = _sync("lock", "--state", state, "--owner", "b")
    assert not busy["ok"] and "held by a" in busy["error"]
    assert not _sync("unlock", "--state", state, "--owner", "b")["ok"]
    assert _sync("unlock", "--state", state, "--owner", "a")["ok"]
    assert _sync("lock", "--state", state, "--owner", "b")["ok"]


def test_a_stale_lock_is_taken_over(tmp_path) -> None:
    state = str(tmp_path / "state")
    assert _sync("lock", "--state", state, "--owner", "dead")["ok"]
    taken = _sync("lock", "--state", state, "--owner", "new", "--stale-after", "0")
    assert taken["ok"]


# ----- the whole session ---------------------------------------------------------------------


def test_live_session_runs_the_app_and_leaves_the_copy_as_it_was(repo, tmp_path) -> None:
    root, base, head = repo
    before = _hashes(root)
    port = _free_port()
    notes: list[str] = []
    with live_session(
        _config(root, port),
        base_sha=base,
        head_sha=head,
        branch="ai-factory/change",
        local_state_root=tmp_path / "states",
        owner="test",
        progress=notes.append,
    ) as session:
        assert session.status == "run_live", session.failure
        assert session.health_status == 200
        assert dict(session.route_statuses) == {"/src/page.html": 200, "/missing.html": 404}
        # The app serves the CHANGED file while the session is open.
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/src/page.html", timeout=5) as r:
            assert r.read() == b"<h1>new</h1>\n"
        assert "route:/missing.html" in session.refs
        text = session.summary_text()
        assert "route:/missing.html -> HTTP 404" in text
        assert "dependency files changed: package.json" in text
    assert session.restored_cleanly, session.restore_notes
    assert _hashes(root) == before
    with pytest.raises(OSError):  # the app was stopped
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
    # The lock was released: a second session can start.
    copy = DemoCopy(_config(root, port), local_state_root=tmp_path / "states")
    copy.lock()
    copy.unlock()


def test_a_build_failure_is_reported_not_raised_and_the_copy_is_restored(repo, tmp_path) -> None:
    root, base, head = repo
    before = _hashes(root)
    cfg = _config(
        root,
        _free_port(),
        build=[sys.executable, "-c", "import sys; print('Type error in page'); sys.exit(2)"],
    )
    with live_session(
        cfg, base_sha=base, head_sha=head, branch=None,
        local_state_root=tmp_path / "s", owner="t",
    ) as session:  # fmt: skip
        assert session.status == "build_failed"
        assert "exit code 2" in (session.failure or "")
        assert "Type error in page" in session.failure_log
    assert _hashes(root) == before


def test_an_app_that_never_answers_is_start_failed(repo, tmp_path) -> None:
    root, base, head = repo
    cfg = _config(
        root, _free_port(),
        start=[sys.executable, "-c", "print('crashing'); raise SystemExit(1)"],
        ready_timeout_s=5,
    )  # fmt: skip
    with live_session(
        cfg, base_sha=base, head_sha=head, branch=None,
        local_state_root=tmp_path / "s", owner="t",
    ) as session:  # fmt: skip
        assert session.status == "start_failed"
        assert "did not answer" in (session.failure or "")


def test_a_missing_commit_stops_before_touching_the_copy(repo, tmp_path) -> None:
    root, base, _head = repo
    before = _hashes(root)
    with pytest.raises(DemoCopyError, match="not reachable"):
        with live_session(
            _config(root, _free_port()), base_sha=base, head_sha="f" * 40, branch=None,
            local_state_root=tmp_path / "s", owner="t",
        ):  # fmt: skip
            pass
    assert _hashes(root) == before


# ----- config, ssh and docker ----------------------------------------------------------------


def test_demo_configs_load_from_a_machine_local_file(tmp_path) -> None:
    path = tmp_path / "demo-copies.yaml"
    path.write_text(
        "group/web:\n"
        "  path: /srv/demo/web\n"
        "  start: npx next start -p 3100\n"
        "  build: npm run build\n"
        "  url: http://127.0.0.1:3100\n"
        "group/app:\n"
        "  kind: mobile\n"
        "  path: /srv/demo/app\n"
    )
    configs = load_demo_configs(path)
    web, app = configs["group/web"], configs["group/app"]
    assert web.start == ["npx", "next", "start", "-p", "3100"] and web.runs_live
    assert web.port == 3100 and web.slug == "group-web"
    assert not app.runs_live  # mobile apps are judged from code only
    assert load_demo_configs(tmp_path / "absent.yaml") == {}


def test_shell_operators_are_not_allowed_in_commands() -> None:
    with pytest.raises(ValueError, match="no shell operators"):
        DemoConfig(project="p", path="/x", start="npm run build && npm start")


def test_ssh_commands_are_quoted_and_never_interactive() -> None:
    ssh = SshRuntime("ubuntu@demo-host")
    remote = ssh.remote_command(
        ["git", "-C", "/srv/my demo", "show", "abc:src/a b.js"], cwd="/srv/my demo",
        env={"NODE_ENV": "production"},
    )  # fmt: skip
    assert remote == (
        "cd '/srv/my demo' && env NODE_ENV=production git -C '/srv/my demo' show 'abc:src/a b.js'"
    )
    argv = ssh.ssh_argv(remote)
    assert argv[:3] == ["ssh", "-o", "BatchMode=yes"] and argv[-2] == "ubuntu@demo-host"
    with pytest.raises(ValueError):
        SshRuntime("-oProxyCommand=evil")


def test_docker_mode_mounts_only_the_copy_and_its_env_file(tmp_path) -> None:
    cfg = DemoConfig(
        project="group/web", path="/srv/demo/web", container="docker", image="node:22",
        env_file=".env.local", start="npx next start -p 3000", url="http://127.0.0.1:3100",
        container_port=3000,
    )  # fmt: skip
    copy = DemoCopy(cfg, local_state_root=tmp_path)
    copy._uid = "1000:1000"
    argv = copy.docker_argv("app", ["npx", "next", "start"], detached=True)
    joined = " ".join(argv)
    assert "-v /srv/demo/web:/app" in joined
    assert "--env-file /srv/demo/web/.env.local" in joined
    assert "-p 127.0.0.1:3100:3000" in joined
    assert "--label gtaf.factory=1" in joined and "--cap-drop ALL" in joined
    assert "/etc/gtaf-factory" not in joined
    assert [a for a in argv if a == "-v"] == ["-v"]  # exactly one mount


def test_docker_mode_can_mount_a_dotenv_file_read_only(tmp_path) -> None:
    cfg = DemoConfig(
        project="group/web", path="/srv/demo/web", container="docker", image="node:24",
        env_file="/secure/web.env", env_mount=".env.production.local",
        start="npx next start -p 3000", url="http://127.0.0.1:3100",
    )  # fmt: skip
    copy = DemoCopy(cfg, local_state_root=tmp_path)
    copy._uid = "1000:1000"
    joined = " ".join(copy.docker_argv("build", ["npx", "next", "build"]))
    assert "-v /secure/web.env:/app/.env.production.local:ro" in joined
    assert "--env-file" not in joined
    with pytest.raises(ValueError):
        DemoConfig(project="p", path="/x", start="a", env_mount="../../etc/passwd")
