"""The real gateway and a real app container: the running-app topology end to end (C1, C2).

Needs a Docker daemon, ``ai-factory-preview:0.2.0`` and ``ai-factory-preview-gateway:0.1.0``
(``sandbox/preview/build_image.sh``, ``sandbox/preview_gateway/build_image.sh``); skipped
otherwise. It creates its own two networks, starts a tiny Node server in a local copy's ``repo``
folder through ``DockerRunner.start_detached``, reaches it only through the gateway on 127.0.0.1,
edits a file on the host and sees the change, and checks what the app container cannot do.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
import time
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.models import SandboxSpec
from tests.sandbox.integration.conftest import SHIPPED_POLICY, _RootOnly

pytestmark = pytest.mark.docker

IMAGE = "ai-factory-preview:0.2.0"
GATEWAY = "ai-factory-preview-gateway:0.1.0"
SERVER = """const http = require("http");
const fs = require("fs");
http.createServer((req, res) => {
  res.setHeader("Content-Type", "text/plain");
  res.end(fs.readFileSync("message.txt", "utf8"));
}).listen(3000, "0.0.0.0");
"""


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=120, check=False
    )


def _problem() -> str | None:
    try:
        if docker("info", "--format", "{{.ServerVersion}}").returncode != 0:
            return "docker daemon not reachable"
        for image in (IMAGE, GATEWAY):
            if docker("image", "inspect", image).returncode != 0:
                return f"{image} is not built"
    except (OSError, subprocess.TimeoutExpired):
        return "docker CLI not available"
    return None


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[dict[str, Any]]:
    problem = _problem()
    if problem:
        pytest.skip(problem)
    suffix = uuid.uuid4().hex[:8]
    serve, egress = f"ai-factory-test-serve-{suffix}", f"ai-factory-test-egress-{suffix}"
    assert docker("network", "create", "--internal", serve).returncode == 0
    assert docker("network", "create", egress).returncode == 0

    factory = tmp_path / "factory"
    repo = factory / "local_copies" / "proj--main-0a1b2c3d" / "repo"
    repo.mkdir(parents=True)
    (repo.parent / ".private").mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "server.js").write_text(SERVER, encoding="utf-8")
    (repo / "message.txt").write_text("version-1", encoding="utf-8")

    root = Path(_RootOnly().factory_workspace_root).resolve()
    settings = SandboxSettings(  # type: ignore[call-arg]
        _env_file=None,
        factory_workspace_root=str(root),
        sandbox_image_allowed_prefixes="ai-factory-preview:",
        local_preview_app_enabled=True,
        local_copy_root_path=str(factory / "local_copies"),
        preview_serve_network=serve,
        preview_gateway_egress_network=egress,
    )
    runner = DockerRunner(
        SHIPPED_POLICY, cli=DockerCli(timeout_seconds=120), settings=settings, project_dir=factory
    )
    started: list[str] = []
    try:
        yield {"runner": runner, "repo": repo, "started": started}
    finally:
        for name in started:
            docker("rm", "-f", "-v", name)
        docker("network", "rm", serve)
        docker("network", "rm", egress)

        def onerror(func: Any, path: str, _exc: Any) -> None:
            Path(path).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            func(path)

        shutil.rmtree(factory, onerror=onerror)


def fetch(port: int, timeout: float = 40.0) -> str:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as response:
                return response.read().decode()
        except OSError as exc:
            last = exc
            time.sleep(0.5)
    raise AssertionError(f"no answer through the gateway: {last}")


def test_the_app_is_reachable_only_through_the_gateway_on_loopback(stack) -> None:
    runner: DockerRunner = stack["runner"]
    repo: Path = stack["repo"]
    spec = SandboxSpec(
        workflow_id="gw-it",
        run_id="session-1",
        workspace_path=repo,
        command=["node", "server.js"],
        image=IMAGE,
        memory="1g",
    )
    app = runner.start_detached(spec)
    stack["started"].append(app.name)
    gateway = runner.start_gateway(app, target_port=3000)
    stack["started"].append(gateway.name)

    assert fetch(gateway.host_port) == "version-1"

    # a host edit is seen by the running container (the bind mount is live)
    (repo / "message.txt").write_text("version-2", encoding="utf-8")
    assert fetch(gateway.host_port) == "version-2"

    # the published port is bound to loopback only; the app container publishes nothing
    ports = docker("port", gateway.name).stdout
    assert ports.strip() and all(
        line.split("-> ")[1].startswith("127.0.0.1:") for line in ports.splitlines()
    )
    app_ports = docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", app.name).stdout
    assert app_ports.strip() in {"{}", "null"}

    # the app container has no way out: no route, and no name resolution
    outbound = docker(
        "exec", app.name, "node", "-e",
        "const net=require('net');"
        "net.connect({host:'1.1.1.1',port:80,timeout:4000})"
        ".on('connect',()=>{console.log('CONNECTED');process.exit(0)})"
        ".on('error',e=>{console.log('ERR '+e.code);process.exit(0)})"
        ".on('timeout',()=>{console.log('ERR TIMEOUT');process.exit(0)})",
    )  # fmt: skip
    assert "CONNECTED" not in outbound.stdout and "ERR" in outbound.stdout, outbound
    lookup = docker(
        "exec", app.name, "node", "-e",
        "require('dns').lookup('example.com',"
        "(e)=>{console.log(e?'ERR '+e.code:'RESOLVED');process.exit(0)})",
    )  # fmt: skip
    assert "RESOLVED" not in lookup.stdout, lookup

    # .git is read-only inside the app container
    write = docker("exec", app.name, "sh", "-c", "echo x > /workspace/.git/probe && echo WROTE")
    assert "WROTE" not in write.stdout, write

    # the gateway cannot write anywhere and has no capabilities
    gw_write = docker("exec", gateway.name, "sh", "-c", "echo x > /opt/probe && echo WROTE")
    assert "WROTE" not in gw_write.stdout

    assert runner.stop_container("gw-it", gateway.name) is True
    assert runner.stop_container("gw-it", app.name) is True
    assert docker("inspect", app.name).returncode != 0
    assert docker("inspect", gateway.name).returncode != 0


def test_the_gateway_logs_its_connection_counter(stack) -> None:
    runner: DockerRunner = stack["runner"]
    spec = SandboxSpec(
        workflow_id="gw-it",
        run_id="session-2",
        workspace_path=stack["repo"],
        command=["node", "server.js"],
        image=IMAGE,
        memory="1g",
    )
    app = runner.start_detached(spec)
    stack["started"].append(app.name)
    gateway = runner.start_gateway(app, target_port=3000)
    stack["started"].append(gateway.name)
    fetch(gateway.host_port)
    deadline = time.monotonic() + 25
    stat_line = ""
    while time.monotonic() < deadline:
        lines = [
            x for x in runner.container_logs(gateway.name).splitlines() if x.startswith("STAT ")
        ]
        if lines and int(lines[-1].split()[2]) >= 1:
            stat_line = lines[-1]
            break
        time.sleep(1)
    assert stat_line, "no STAT line with a connection counted"
