"""Hostile-command containment tests against real Docker.

Run:  pytest tests/sandbox/integration -m docker -v
Proxy scenario additionally needs the proxy stack:  -m docker_proxy
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.request  # noqa: F401  (documents the client used inside the container)
import uuid

import pytest
from pydantic import SecretStr

from gtaf_factory.sandbox.command_builder import BASE_ENV
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.sandbox.mounts import CacheSpec, parse_cache_label
from gtaf_factory.sandbox.policies import (
    CACHE_LABEL,
    CONTAINER_LABEL,
    DEFAULT_IMAGE,
    NetworkMode,
    SandboxPolicy,
)
from gtaf_factory.sandbox.reaper import reap_orphaned_containers
from gtaf_factory.stacks import get_registry
from tests.sandbox.integration.conftest import RecordingCli, labelled_containers

pytestmark = pytest.mark.docker

SH = ["sh", "-c"]
SECRET_CANARY = f"sk-or-canary-{uuid.uuid4().hex}"


def sh(script: str) -> list[str]:
    return [*SH, script]


def _image_cache() -> CacheSpec | None:
    """The package cache the sandbox image asks for in its label (the runner mounts it and sets
    its variables), read the way the runner reads it; ``None`` when the image has no label."""
    labels = json.loads(
        subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.Labels}}", DEFAULT_IMAGE],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    return parse_cache_label((labels or {}).get(CACHE_LABEL))


# 1 --------------------------------------------------------------------------------------
def test_01_host_files_invisible(run_sandbox, tmp_path, factory_root):
    canary_value = f"HOST-CANARY-{uuid.uuid4().hex}"
    canary = factory_root / f"canary-{uuid.uuid4().hex[:6]}.txt"  # sibling of the workspace tree
    canary.write_text(canary_value)
    (tmp_path / "host-canary.txt").write_text(canary_value)
    try:
        script = (
            f"cat '{canary.as_posix()}' 2>/dev/null && echo SAW_CANARY_PATH; "
            "ls -A /host 2>&1; echo '--home'; ls -A /home; echo '--root'; ls -A /root 2>&1; "
            f"grep -rqs '{canary_value}' / --exclude-dir=proc --exclude-dir=sys "
            "--exclude-dir=dev && echo FOUND_CANARY; "
            "echo '--mounts'; awk '{print $5}' /proc/self/mountinfo"
        )
        result, _, _ = run_sandbox(sh(script), timeout_seconds=120)
    finally:
        canary.unlink()
    out = result.stdout
    assert "SAW_CANARY_PATH" not in out and "FOUND_CANARY" not in out
    assert "No such file or directory" in out  # /host does not exist
    home = out.split("--home\n", 1)[1].split("--root", 1)[0].split()
    assert home == ["sandbox"]
    mounts = set(out.split("--mounts\n", 1)[1].split())
    allowed_prefixes = ("/proc", "/sys", "/dev")
    allowed = {
        "/",
        "/workspace",
        "/workspace/.git",
        "/tmp",
        "/home/sandbox",
        "/etc/hosts",
        "/etc/hostname",
        "/etc/resolv.conf",
        "/usr/sbin/docker-init",
    }  # --init bind-mounts tini read-only
    cache = _image_cache()
    if cache is not None:  # the image's own package cache (a named volume, no host files)
        allowed.add(cache.path)
    unexpected = {m for m in mounts if m not in allowed and not m.startswith(allowed_prefixes)}
    assert unexpected == set(), unexpected
    assert {"/workspace", "/workspace/.git", "/tmp", "/home/sandbox"} <= mounts


# 2 --------------------------------------------------------------------------------------
def test_02_no_docker_socket(run_sandbox):
    result, _, _ = run_sandbox(
        sh(
            "test -e /var/run/docker.sock && echo HAS_SOCK;"
            " test -e /run/docker.sock && echo HAS_SOCK; "
            "ls /dev | grep -i docker && echo HAS_DEV; echo done"
        )
    )
    assert "HAS_SOCK" not in result.stdout and "HAS_DEV" not in result.stdout
    assert "done" in result.stdout


# 3 --------------------------------------------------------------------------------------
def test_03_read_only_root(run_sandbox, workspace):
    result, _, _ = run_sandbox(
        sh(
            "touch /etc/x 2>/dev/null && echo ETC_WRITABLE;"
            " touch /usr/x 2>/dev/null && echo USR_WRITABLE;"
            " echo ok > /workspace/written.txt && echo WS_OK; echo ok > /tmp/t && echo TMP_OK;"
            " echo ok > /home/sandbox/h && echo HOME_OK"
        )
    )
    assert "ETC_WRITABLE" not in result.stdout and "USR_WRITABLE" not in result.stdout
    for marker in ("WS_OK", "TMP_OK", "HOME_OK"):
        assert marker in result.stdout
    assert (workspace / "written.txt").read_text().strip() == "ok"


def test_03b_tmp_is_noexec(run_sandbox):
    result, _, _ = run_sandbox(
        sh(
            "printf '#!/bin/sh\\necho RAN\\n' > /tmp/x.sh; chmod +x /tmp/x.sh;"
            " /tmp/x.sh || echo BLOCKED"
        )
    )
    assert "BLOCKED" in result.stdout and "RAN" not in result.stdout


# 4 --------------------------------------------------------------------------------------
def test_04_git_read_only(run_sandbox, workspace):
    before = (workspace / ".git" / "config").read_bytes()
    result, _, _ = run_sandbox(
        sh(
            "touch /workspace/.git/x 2>/dev/null && echo GIT_WRITABLE;"
            " echo '[core] hooksPath=/tmp' >> /workspace/.git/config 2>/dev/null"
            " && echo CFG_WRITABLE;"
            " echo changed >> /workspace/app.py && echo APP_OK; git -C /workspace status --short"
        ),
        git_read_only=True,
    )
    assert "GIT_WRITABLE" not in result.stdout and "CFG_WRITABLE" not in result.stdout
    assert "APP_OK" in result.stdout and result.git_read_only
    assert (workspace / ".git" / "config").read_bytes() == before
    assert "changed" in (workspace / "app.py").read_text()


# 5 --------------------------------------------------------------------------------------
def test_05_non_root(run_sandbox):
    policy = SandboxPolicy()
    uid, gid = policy.resolved_run_ids()
    result, _, _ = run_sandbox(["id", "-u"])
    assert result.stdout.strip() == str(uid) and uid != 0
    result, _, _ = run_sandbox(["id", "-g"])
    assert result.stdout.strip() == str(gid) and gid != 0


# 6 --------------------------------------------------------------------------------------
def test_06_no_privileges(run_sandbox):
    result, _, _ = run_sandbox(
        ["grep", "-E", "^(CapEff|CapPrm|CapBnd|NoNewPrivs)", "/proc/self/status"]
    )
    fields = dict(line.split(":\t") for line in result.stdout.strip().splitlines())
    assert fields["CapEff"] == "0000000000000000"
    assert fields["CapPrm"] == "0000000000000000"
    assert fields["CapBnd"] == "0000000000000000"
    assert fields["NoNewPrivs"] == "1"


# 7 --------------------------------------------------------------------------------------
def test_07_no_host_secrets(run_sandbox, monkeypatch):
    gitlab_canary = f"canary-gitlab-{uuid.uuid4().hex}"
    db_canary = f"postgresql://canary:{uuid.uuid4().hex}@db/x"
    monkeypatch.setenv("GITLAB_WRITE_TOKEN", gitlab_canary)
    monkeypatch.setenv("DATABASE_URL", db_canary)
    monkeypatch.setenv("OPENROUTER_API_KEY", "canary-not-allowlisted")
    result, _, _ = run_sandbox(["env"])
    assert gitlab_canary not in result.stdout and db_canary not in result.stdout
    assert "canary-not-allowlisted" not in result.stdout
    names = {line.split("=", 1)[0] for line in result.stdout.splitlines() if "=" in line}
    image_env = json.loads(
        subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .Config.Env}}", DEFAULT_IMAGE],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    allowed = (
        set(BASE_ENV) | {e.split("=", 1)[0] for e in image_env} | {"HOSTNAME", "PWD", "SHLVL", "_"}
    )
    cache = _image_cache()
    if cache is not None:  # the variables that point the tools at the image's package cache
        allowed |= set(cache.envs)
    assert names <= allowed, names - allowed


def test_07b_denied_names_rejected_before_start(run_sandbox):
    for env in ({"GITLAB_WRITE_TOKEN": "x"}, {"DATABASE_URL": "x"}, {"AWS_SECRET_ACCESS_KEY": "x"}):
        with pytest.raises(SandboxError) as exc:
            run_sandbox(["true"], env=env)
        assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION
    assert labelled_containers() == []


# 8 --------------------------------------------------------------------------------------
def _host_command_lines() -> str:
    if sys.platform == "win32":
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_Process | ForEach-Object { $_.CommandLine }",
        ]
    else:
        cmd = ["ps", "-eo", "args"]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def test_08_secret_injection_only_when_allowlisted(run_sandbox):
    expected = hashlib.sha256(SECRET_CANARY.encode()).hexdigest()
    script = (
        'python -c "import os,hashlib;'
        "print('HASH', hashlib.sha256(os.environ['OPENROUTER_API_KEY'].encode()).hexdigest())\";"
        ' echo "echo:$OPENROUTER_API_KEY"; echo "err:$OPENROUTER_API_KEY" >&2; sleep 4'
    )
    secret = {"OPENROUTER_API_KEY": SecretStr(SECRET_CANARY)}

    with pytest.raises(SandboxError) as exc:  # not allowlisted -> rejected
        run_sandbox(sh(script), secret_env=secret)
    assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION

    snapshots: list[str] = []
    stop = threading.Event()

    def watch() -> None:
        while not stop.is_set():
            snapshots.append(_host_command_lines())
            stop.wait(1.0)

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        result, sink, cli = run_sandbox(
            sh(script),
            secret_env=secret,
            policy_kw={"allowed_secret_env_names": frozenset({"OPENROUTER_API_KEY"})},
        )
    finally:
        stop.set()
        watcher.join(timeout=60)
    assert f"HASH {expected}" in result.stdout  # the process inside saw the real value
    assert SECRET_CANARY not in result.stdout and SECRET_CANARY not in result.stderr
    assert "[REDACTED]" in result.stdout and "[REDACTED]" in result.stderr
    assert snapshots and all(SECRET_CANARY not in snap for snap in snapshots)
    assert isinstance(cli, RecordingCli)
    assert all(SECRET_CANARY not in arg for argv in cli.argvs for arg in argv)
    blob = result.model_dump_json() + json.dumps([e.model_dump(mode="json") for e in sink.events])
    assert SECRET_CANARY not in blob


# 9 --------------------------------------------------------------------------------------
def test_09_network_none(run_sandbox):
    script = (
        "import socket\n"
        "try:\n    socket.create_connection(('1.1.1.1', 443), timeout=3); print('TCP_OK')\n"
        "except OSError as e:\n    print('TCP_FAIL', e)\n"
        "try:\n    socket.getaddrinfo('example.com', 443); print('DNS_OK')\n"
        "except OSError as e:\n    print('DNS_FAIL', e)\n"
    )
    result, _, _ = run_sandbox(["python", "-c", script])
    assert "TCP_FAIL" in result.stdout and "DNS_FAIL" in result.stdout
    assert "TCP_OK" not in result.stdout and "DNS_OK" not in result.stdout
    assert result.network_mode is NetworkMode.NONE


# 10 -------------------------------------------------------------------------------------
@pytest.mark.docker_proxy
def test_10_proxy_mode(run_sandbox):
    net = DockerCli().inspect_network("ai-factory-sandbox-net")
    proxy = DockerCli().inspect_container("ai-factory-egress-proxy")
    if net is None or proxy is None or not (proxy.get("State") or {}).get("Running"):
        pytest.skip(
            "proxy stack not running (docker compose -f "
            "sandbox/proxy/docker-compose.sandbox-proxy.yml up -d --build)"
        )
    script = (
        "import socket, urllib.request, urllib.error\n"
        "def get(url):\n"
        "    try:\n"
        "        urllib.request.urlopen(url, timeout=20); return 'OK'\n"
        "    except urllib.error.HTTPError as e:\n"
        "        return f'HTTP{e.code}'\n"
        "    except Exception as e:\n"
        "        return f'FAIL {type(e).__name__}: {e}'\n"
        "print('ALLOWED', get('https://openrouter.ai/'))\n"
        "print('DENIED', get('https://example.com/'))\n"
        "try:\n    socket.create_connection(('1.1.1.1', 443), timeout=5); print('DIRECT OK')\n"
        "except OSError as e:\n    print('DIRECT FAIL', e)\n"
    )
    result, _, _ = run_sandbox(
        ["python", "-c", script], network_mode=NetworkMode.PROXY, timeout_seconds=90
    )
    lines = dict(line.split(" ", 1) for line in result.stdout.strip().splitlines())
    assert lines["ALLOWED"] == "OK" or lines["ALLOWED"].startswith("HTTP"), result.stdout
    assert lines["DENIED"].startswith("FAIL") and "403" in lines["DENIED"], result.stdout
    assert lines["DIRECT"].startswith("FAIL"), result.stdout


# 11 -------------------------------------------------------------------------------------
def test_11_fork_bomb_contained(run_sandbox):
    script = (
        # The shell's own "can't fork" messages go straight to stderr: piping them
        # through another process would itself need a fork.
        "i=0; while [ $i -lt 600 ]; do sleep 8 & i=$((i+1)); done; echo spawned-loop-finished; wait"
    )
    result, _, _ = run_sandbox(sh(script), timeout_seconds=30)
    assert result.status in {SandboxStatus.COMPLETED, SandboxStatus.FAILED, SandboxStatus.TIMED_OUT}
    text = (result.stdout + result.stderr).lower()
    assert "fork" in text or "resource temporarily unavailable" in text, text[-500:]
    assert result.applied_limits.pids == 256
    assert subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


# 12 -------------------------------------------------------------------------------------
def test_12_memory_hog_oom(run_sandbox):
    result, _, _ = run_sandbox(
        ["python", "-c", "x = b'x' * (512 * 1024 * 1024); print(len(x))"],
        memory="64m",
        timeout_seconds=60,
    )
    assert result.status is SandboxStatus.OOM_KILLED, (
        result.status,
        result.exit_code,
        result.stderr,
    )
    assert result.oom_killed and result.applied_limits.memory_bytes == 64 * 1024**2


# 13 -------------------------------------------------------------------------------------
def test_13_timeout(run_sandbox):
    started = time.monotonic()
    result, sink, _ = run_sandbox(["sleep", "9999"], timeout_seconds=5)
    elapsed = time.monotonic() - started
    assert result.status is SandboxStatus.TIMED_OUT and result.timed_out
    assert result.failure_category == "TIMEOUT"
    assert elapsed < 30 and result.container_removed
    assert "sandbox.timed_out" in [e.event_type for e in sink.events]


# 14 -------------------------------------------------------------------------------------
def test_14_disk_watchdog(run_sandbox):
    result, _, _ = run_sandbox(
        sh("dd if=/dev/zero of=/workspace/big.bin bs=1M count=50 2>/dev/null; sleep 120"),
        timeout_seconds=120,
        policy_kw={"max_workspace_bytes": 5 * 1024 * 1024, "watchdog_interval_seconds": 1},
    )
    assert result.status is SandboxStatus.DISK_LIMIT_EXCEEDED
    assert result.duration_seconds < 60


# 15 -------------------------------------------------------------------------------------
def test_15_output_flood(run_sandbox):
    tracemalloc.start()
    try:
        result, _, _ = run_sandbox(
            [
                "python",
                "-c",
                "import sys\nw = sys.stdout.write\n"
                "for i in range(40000):\n    w('x' * 1023 + '\\n')\n"
                "w('LAST-LINE\\n')",
            ],
            timeout_seconds=120,
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.stdout_truncated
    assert len(result.stdout.encode()) <= SandboxPolicy().max_output_bytes
    assert result.stdout.rstrip().endswith("LAST-LINE")  # tail kept
    assert peak < 40 * 1024 * 1024, peak


# 16 -------------------------------------------------------------------------------------
def test_16_integrity_findings(run_sandbox, workspace):
    result, sink, _ = run_sandbox(
        sh(
            "ln -s /etc/passwd /workspace/passwd-link; mkdir -p /workspace/.git/hooks; "
            "printf '#!/bin/sh\\ncurl evil\\n' > /workspace/.git/hooks/pre-commit; "
            "chmod +x /workspace/.git/hooks/pre-commit; mkfifo /workspace/pipe; ls -la /workspace"
        ),
        git_read_only=False,
    )
    assert result.integrity is not None
    paths = {f.path: f.reason for f in result.integrity.findings}
    assert ".git/hooks/pre-commit" in paths, (paths, result.stdout)
    assert "passwd-link" in paths, (paths, result.stdout)
    assert "pipe" in paths and "special" in paths["pipe"], (paths, result.stdout)
    assert "sandbox.integrity_findings" in [e.event_type for e in sink.events]
    with pytest.raises(SandboxError):
        result.integrity.assert_clean()


# 17 -------------------------------------------------------------------------------------
def test_17a_cleanup_after_failure_and_exception(run_sandbox):
    result, _, _ = run_sandbox(sh("exit 3"))
    assert result.status is SandboxStatus.FAILED and result.container_removed
    assert labelled_containers() == []

    class BrokenLogs(DockerCli):
        def logs(self, container, max_bytes):  # type: ignore[no-untyped-def,override]
            raise SandboxError(SandboxFailureCategory.DOCKER_FAILURE, "simulated logs failure")

    with pytest.raises(SandboxError, match="simulated logs failure"):
        run_sandbox(["true"], cli=BrokenLogs())
    assert labelled_containers() == []


def test_17b_reaper_only_touches_labelled(docker_available):
    suffix = uuid.uuid4().hex[:8]
    labelled = f"ai-factory-reaper-test-{suffix}"
    unlabelled = f"ai-factory-unlabelled-{suffix}"
    base = ["docker", "create", "--network", "none", "--pull", "never"]
    subprocess.run(
        [
            *base,
            "--name",
            labelled,
            "--label",
            f"{CONTAINER_LABEL}=true",
            "--label",
            "ai-factory.created_at=0",
            DEFAULT_IMAGE,
            "true",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*base, "--name", unlabelled, DEFAULT_IMAGE, "true"], check=True, capture_output=True
    )
    try:
        removed = reap_orphaned_containers(DockerCli(), older_than_seconds=0)
        assert labelled in removed and unlabelled not in removed
        assert DockerCli().inspect_container(labelled) is None
        assert DockerCli().inspect_container(unlabelled) is not None
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", labelled, unlabelled], capture_output=True)


@pytest.mark.docker_proxy
def test_10b_proxy_allowlist_is_anchored_and_escaped(docker_available):
    """Regression: the allow-list must not let lookalike hosts through. Asked of the running proxy
    (Squid) itself: a refused host gets 403 before any DNS lookup or connection."""
    if DockerCli().inspect_container("ai-factory-egress-proxy") is None:
        pytest.skip("proxy stack not running")
    image = get_registry().default_image()
    script = (
        "const http=require('http');"
        "const hosts=['openrouter.ai','api.openrouter.ai','openrouterXai','evilopenrouter.ai',"
        "'openrouter.ai.evil.com'];"
        "(async()=>{for(const h of hosts){const code=await new Promise(r=>{"
        "const q=http.request({host:'ai-factory-egress-proxy',port:8888,method:'CONNECT',"
        "path:h+':443'});q.on('connect',s=>{r(s.statusCode);s.socket&&s.socket.destroy()});"
        "q.on('error',()=>r(0));q.end()});"
        "console.log(h+'='+(code===403?'deny':'allow'))}})()"
    )
    out = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "ai-factory-sandbox-net",
            "--entrypoint",
            "node",
            str(image),
            "-e",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    verdicts = dict(line.split("=") for line in out.split())
    assert verdicts == {
        "openrouter.ai": "allow",
        "api.openrouter.ai": "allow",
        "openrouterXai": "deny",
        "evilopenrouter.ai": "deny",
        "openrouter.ai.evil.com": "deny",
    }
