"""Docker CLI choke point, integrity checks, reaper and the introspection guard."""

from __future__ import annotations

import io
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.redaction import default_redactor
from gtaf_factory.sandbox.docker_cli import ALLOWED_COMMANDS, DockerCli, _decode_tail, _drain_tail
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.integrity import (
    check_workspace,
    snapshot_workspace,
    workspace_size_exceeds,
)
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.reaper import reap_orphaned_containers
from tests.sandbox.unit.conftest import SECRET, RecordingSink


class _Done:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


@pytest.fixture
def captured(monkeypatch):
    calls: list[dict] = []

    def fake_run(cmd, **kw):
        calls.append({"cmd": cmd, **kw})
        return _Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def expect(category, fn, *a, **kw) -> SandboxError:
    with pytest.raises(SandboxError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


# ----- CLI choke point --------------------------------------------------------------------


@pytest.mark.parametrize("args", sorted([list(c) for c in ALLOWED_COMMANDS]))
def test_allowed_commands_pass(captured, args):
    DockerCli().run(args)
    assert captured[0]["cmd"][1 : 1 + len(args)] == args


def test_disallowed_commands(captured):
    for args in [
        ["exec", "c", "sh"],
        ["cp", "c:/etc/passwd", "."],
        ["run", "alpine"],
        ["build", "."],
        ["pull", "alpine"],
        ["push", "x"],
        ["commit", "c"],
        ["save", "x"],
        ["load"],
        ["system", "prune", "-f"],
        ["volume", "ls"],
        ["network", "create", "x"],
        ["image", "rm", "x"],
        ["--host", "tcp://evil:2375", "ps"],
        ["-H", "x", "ps"],
        [],
        ["compose", "up"],
    ]:
        expect(SandboxFailureCategory.POLICY_VIOLATION, DockerCli().run, args)
        assert captured == []


def test_never_shell_and_always_timeout(captured):
    DockerCli(timeout_seconds=7).run(["ps"])
    call = captured[0]
    assert isinstance(call["cmd"], list) and call.get("shell") is not True
    assert call["timeout"] == 7


def test_minimal_environment(captured, monkeypatch):
    monkeypatch.setenv("GITLAB_WRITE_TOKEN", "canary-gitlab")
    monkeypatch.setenv("DATABASE_URL", "postgres://canary")
    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/docker_engine")
    DockerCli().run(["ps"])
    env = captured[0]["env"]
    assert "GITLAB_WRITE_TOKEN" not in env and "DATABASE_URL" not in env
    assert env["DOCKER_HOST"] == "npipe:////./pipe/docker_engine"
    allowed = {"PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}
    if sys.platform == "win32":
        allowed |= {"SYSTEMROOT", "USERPROFILE"}
    assert set(env) <= allowed


def test_secrets_only_for_create(captured):
    secret = {"OPENROUTER_API_KEY": SecretStr(SECRET)}
    expect(SandboxFailureCategory.POLICY_VIOLATION, DockerCli().run, ["ps"], secret_env=secret)
    DockerCli().run(["create", "--name", "x", "img"], secret_env=secret)
    call = captured[-1]
    assert call["env"]["OPENROUTER_API_KEY"] == SECRET
    assert all(SECRET not in part for part in call["cmd"])


def test_cli_blocks_forbidden_create_flags(captured):
    expect(
        SandboxFailureCategory.POLICY_VIOLATION, DockerCli().run, ["create", "--privileged", "img"]
    )
    DockerCli().run(["create", "img", "--privileged"])  # after the image: container argv


def test_timeout_maps_to_timeout(monkeypatch):
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("docker", 1)

    monkeypatch.setattr(subprocess, "run", boom)
    err = expect(SandboxFailureCategory.TIMEOUT, DockerCli().run, ["info"])
    assert err.retryable


def test_missing_binary_is_unavailable():
    err = expect(
        SandboxFailureCategory.DOCKER_UNAVAILABLE,
        DockerCli(executable="definitely-not-docker-xyz").run,
        ["info"],
    )
    assert err.retryable


@pytest.mark.parametrize(
    "stderr",
    [
        "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon "
        "running?",
        'error during connect: Get "http://%2F%2F.%2Fpipe%2Fdocker_engine/v1.47/info": open '
        "//./pipe/docker_engine: The system cannot find the file specified.",
    ],
)
def test_daemon_unavailable_mapping(monkeypatch, stderr):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(1, "", stderr))
    expect(SandboxFailureCategory.DOCKER_UNAVAILABLE, DockerCli().run, ["info"])


def test_other_failures_are_docker_failure_and_redacted(monkeypatch):
    default_redactor.register(SECRET)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(1, "", f"boom {SECRET}"))
    err = expect(SandboxFailureCategory.DOCKER_FAILURE, DockerCli().run, ["start", "x"])
    assert SECRET not in str(err) + str(err.details)


def test_missing_image_inspect_returns_none(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **k: _Done(1, "", "Error: No such image: ai-factory-sandbox:9"),
    )
    assert DockerCli().inspect_image("ai-factory-sandbox:9") is None


def test_inspect_parses_json(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Done(0, '{"Internal": true}', ""))
    assert DockerCli().inspect_network("n") == {"Internal": True}


def test_drain_tail_keeps_tail_and_flags():
    data = b"".join(f"line {i}\n".encode() for i in range(100_000))
    out: dict = {}
    _drain_tail(io.BytesIO(data), 1000, out)
    assert out["truncated"] is True and len(out["data"]) == 1000
    assert out["data"].endswith(b"line 99999\n")
    small: dict = {}
    _drain_tail(io.BytesIO(b"hello"), 1000, small)
    assert small == {"data": b"hello", "truncated": False}


def test_decode_tail_drops_partial_first_line_and_redacts():
    default_redactor.register(SECRET)
    text = _decode_tail(f"{SECRET[5:]}\nsecond {SECRET}\n".encode(), True, default_redactor)
    assert SECRET[5:] not in text and SECRET not in text and text.startswith("second")


# ----- integrity --------------------------------------------------------------------------


def _git_ws(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    (ws / "a.txt").write_text("a\n")
    return ws


def check(ws, snap, **kw):
    return check_workspace(
        ws,
        snap,
        max_total_bytes=kw.get("max_total", 10**10),
    )


def _symlink(link: Path, target: str) -> None:
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("cannot create symlinks here")


def test_clean_workspace(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    (ws / "b.py").write_text("print(1)\n")
    report = check(ws, snap)
    assert report.clean and report.files_scanned > 0
    report.assert_clean()


def test_symlink_escape(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    _symlink(ws / "passwd", "/etc/passwd")
    _symlink(ws / "up", "../../outside")
    _symlink(ws / "ok", "a.txt")
    report = check(ws, snap)
    paths = {f.path for f in report.findings}
    assert {"passwd", "up"} <= paths and "ok" not in paths
    with pytest.raises(SandboxError) as exc:
        report.assert_clean()
    assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs not supported on this platform")
def test_special_files(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    os.mkfifo(ws / "pipe")
    assert any("special" in f.reason for f in check(ws, snap).findings)


def test_git_config_change(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    with (ws / ".git" / "config").open("a") as fh:
        fh.write('[core]\n\tfsmonitor = "evil"\n')
    assert any(f.path == ".git/config" for f in check(ws, snap).findings)


def test_new_and_modified_hooks(tmp_path):
    ws = _git_ws(tmp_path)
    hooks = ws / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    (hooks / "post-checkout").write_text("#!/bin/sh\necho old\n")
    snap = snapshot_workspace(ws)
    (hooks / "pre-commit").write_text("#!/bin/sh\ncurl evil\n")
    (hooks / "post-checkout").write_text("#!/bin/sh\ncurl evil\n")
    (hooks / "new.sample").write_text("ignored\n")
    reasons = {(f.path, f.reason) for f in check(ws, snap).findings}
    assert (".git/hooks/pre-commit", "new git hook") in reasons
    assert (".git/hooks/post-checkout", "modified git hook") in reasons
    assert not any("new.sample" in p for p, _ in reasons)


def test_git_dir_replaced(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    import shutil
    import stat as st

    for dirpath, _dirs, files in os.walk(ws / ".git"):
        for name in files:  # git objects are read-only on Windows
            os.chmod(os.path.join(dirpath, name), st.S_IWRITE | st.S_IREAD)
    shutil.rmtree(ws / ".git")
    (ws / ".git").write_text("gitdir: /tmp/evil\n")
    assert any("replaced" in f.reason for f in check(ws, snap).findings)


def test_head_outside_refs_heads(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    (ws / ".git" / "HEAD").write_text("ref: refs/remotes/origin/main\n")
    assert any(f.path == ".git/HEAD" for f in check(ws, snap).findings)
    (ws / ".git" / "HEAD").write_text("ref: refs/heads/feature\n")
    assert not any(f.path == ".git/HEAD" for f in check(ws, snap).findings)


@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", "server.pem", "x/private.key", "id_rsa", "id_rsa.pub", "SERVER.PEM"],
)
def test_new_forbidden_files(tmp_path, name):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    target = ws / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("secret\n")
    assert any(f.path == name for f in check(ws, snap).findings)


def test_preexisting_forbidden_file_not_reported(tmp_path):
    ws = _git_ws(tmp_path)
    (ws / ".env").write_text("x")
    snap = snapshot_workspace(ws)
    assert check(ws, snap).clean


def test_the_total_size_is_limited_but_a_single_file_is_not(tmp_path):
    ws = _git_ws(tmp_path)
    snap = snapshot_workspace(ws)
    (ws / "big.bin").write_bytes(b"x" * 5000)
    assert check(ws, snap, max_total=10**9).clean  # any size of file is fine
    findings = check(ws, snap, max_total=3000).findings
    assert [f.path for f in findings] == ["."]  # the workspace as a whole is bounded


def test_watchdog_size_walk_exits_early(tmp_path):
    ws = _git_ws(tmp_path)
    (ws / "big.bin").write_bytes(b"x" * 5000)
    exceeded, size = workspace_size_exceeds(ws, 1000)
    assert exceeded and size > 1000
    assert workspace_size_exceeds(ws, 10**9)[0] is False


# ----- reaper -----------------------------------------------------------------------------


class _ReapCli:
    def __init__(self, rows):
        self.rows = rows
        self.removed: list[str] = []
        self.label_asked: list[str] = []

    def list_labelled(self, label):
        self.label_asked.append(label)
        return self.rows

    def remove(self, name):
        self.removed.append(name)


def test_reaper_age_filter_and_label_guard():
    now = 10_000.0
    rows = [
        {
            "Names": "ai-factory-wf-r-old",
            "Labels": "ai-factory.sandbox=true,ai-factory.created_at=1000",
        },
        {
            "Names": "ai-factory-wf-r-new",
            "Labels": "ai-factory.sandbox=true,ai-factory.created_at=9990",
        },
        {"Names": "someone-else", "Labels": "ai-factory.sandbox=true,ai-factory.created_at=1"},
        {"Names": "ai-factory-unlabelled", "Labels": "other=1"},
        {"Names": "ai-factory-noage", "Labels": "ai-factory.sandbox=true"},
    ]
    cli = _ReapCli(rows)
    sink = RecordingSink()
    removed = reap_orphaned_containers(cli, older_than_seconds=60, audit_sink=sink, now=now)
    assert removed == ["ai-factory-wf-r-old", "ai-factory-noage"]
    assert cli.removed == removed
    assert cli.label_asked == ["ai-factory.sandbox=true"]
    assert sink.types() == ["sandbox.orphans_reaped"]


def test_reaper_zero_threshold_reaps_all_labelled():
    rows = [{"Names": "ai-factory-a", "Labels": "ai-factory.sandbox=true,ai-factory.created_at=5"}]
    assert reap_orphaned_containers(_ReapCli(rows), now=5) == ["ai-factory-a"]


# ----- introspection ----------------------------------------------------------------------

DANGEROUS = ("exec", "cp", "pull", "build", "privileged", "push", "commit")


def _public(obj) -> list[str]:
    return [n for n in dir(obj) if not n.startswith("_")]


@pytest.mark.parametrize("cls", [DockerRunner, DockerCli])
def test_no_dangerous_capabilities(cls):
    bad = [
        n
        for n in _public(cls)
        if any(w in n.lower().split("_") or n.lower().startswith(w) for w in DANGEROUS)
    ]
    assert bad == []


def test_spec_has_no_free_form_docker_args():
    fields = set(SandboxSpec.model_fields)
    assert fields == {
        "workflow_id",
        "run_id",
        "workspace_path",
        "command",
        "workdir",
        "image",
        "env",
        "secret_env",
        "timeout_seconds",
        "memory",
        "cpus",
        "pids",
        "network_mode",
        "git_read_only",
        "cache_writable",
        "command_validator",
        "on_output",  # a callback told the stdout lines; it adds nothing to the docker command
    }
    assert not any("arg" in f or "flag" in f or "option" in f or "volume" in f for f in fields)
    assert SandboxSpec.model_config.get("extra") == "forbid"
