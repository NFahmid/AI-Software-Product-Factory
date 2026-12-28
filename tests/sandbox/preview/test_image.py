"""The real preview image: a stable capture renders the same pixels twice (LC-44).

Needs a Docker daemon and the image ``ai-factory-preview:0.2.0`` (built by
``sandbox/preview/build_image.sh``); skipped otherwise. A tiny Node page with a CSS animation, a
transition and a clock is rendered twice with ``stable`` and the clock masked: the difference must
be exactly zero. A page that really changed must show a difference.
"""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode
from tests.sandbox.integration.conftest import SHIPPED_POLICY, _RootOnly

pytestmark = pytest.mark.docker

IMAGE = "ai-factory-preview:0.2.0"
SERVER = """const http = require("http");
const box = process.env.BOX || "#3366cc";
http.createServer((req, res) => {
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.end(`<!doctype html><html><head><style>
    body { font-family: sans-serif; margin: 0; background: #fff; color: #111; }
    h1 { animation: pulse 1s infinite alternate; }
    @keyframes pulse { from { opacity: 0.2 } to { opacity: 1 } }
    .box { width: 200px; height: 80px; background: ${box}; transition: background 2s; }
  </style></head><body><h1>Hello</h1><div class="box"></div>
  <p class="clock">${Date.now()}</p><p>${"lorem ipsum ".repeat(40)}</p></body></html>`);
}).listen(3000, "127.0.0.1");
"""


def _docker_problem() -> str | None:
    try:
        done = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if done.returncode != 0:
            return "docker daemon not reachable"
        image = subprocess.run(
            ["docker", "image", "inspect", IMAGE], capture_output=True, timeout=30, check=False
        )
        if image.returncode != 0:
            return f"{IMAGE} is not built (sandbox/preview/build_image.sh)"
    except (OSError, subprocess.TimeoutExpired):
        return "docker CLI not available"
    return None


@pytest.fixture
def project() -> Iterator[Path]:
    problem = _docker_problem()
    if problem:
        pytest.skip(problem)
    root = Path(_RootOnly().factory_workspace_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    wf_dir = root / f"prev-it-{uuid.uuid4().hex[:10]}"
    repo = wf_dir / "run" / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "server.js").write_text(SERVER, encoding="utf-8")
    yield repo

    def onerror(func: Any, path: str, _exc: Any) -> None:
        Path(path).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(path)

    shutil.rmtree(wf_dir, onerror=onerror)


def runner() -> DockerRunner:
    root = Path(_RootOnly().factory_workspace_root).resolve()
    settings = SandboxSettings(  # type: ignore[call-arg]
        _env_file=None,
        factory_workspace_root=str(root),
        sandbox_image_allowed_prefixes="ai-factory-preview:",
    )
    engine = SHIPPED_POLICY
    return DockerRunner(engine, cli=DockerCli(timeout_seconds=120), settings=settings)


def run(repo: Path, command: list[str], **kw: Any) -> Any:
    spec = SandboxSpec(
        workflow_id="prev-it",
        run_id=uuid.uuid4().hex[:8],
        workspace_path=repo,
        command=command,
        image=IMAGE,
        timeout_seconds=300,
        memory="2g",
        network_mode=NetworkMode.NONE,
        **kw,
    )
    return runner().run(spec, context="validation")


def capture(repo: Path, name: str, *, env: dict[str, str] | None = None) -> Path:
    request = {
        "start": ["node", "server.js"],
        "port": 3000,
        "ready_path": "/",
        "routes": [{"id": "a1b2c3d4e5f60718", "route": "/"}],
        "viewports": [[375, 812]],
        "env": env or {},
        "out_dir": f"/workspace/out-{name}",
        "start_timeout": 60,
        "page_timeout": 60,
        "stable": True,
        "mask": [".clock"],
        "max_height": 4000,
    }
    (repo / f"{name}.json").write_text(json.dumps(request), encoding="utf-8")
    result = run(repo, ["python3", "/opt/ai-factory/capture.py", f"/workspace/{name}.json"])
    manifest = repo / f"out-{name}" / "manifest.json"
    assert manifest.is_file(), (result.stdout[-500:], result.stderr[-500:])
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["error"] is None, data
    page = data["pages"][0]
    assert page["status"] == 200 and page["screenshot"], page
    return repo / f"out-{name}" / page["screenshot"]


def compare(repo: Path, before: Path, after: Path) -> dict[str, Any]:
    request = {
        "pairs": [
            {
                "id": "p",
                "before": f"/workspace/{before.parent.name}/{before.name}",
                "after": f"/workspace/{after.parent.name}/{after.name}",
                "out": "/workspace/diff.png",
            }
        ],
        "result": "/workspace/compare.json",
        "threshold": 16,
    }
    (repo / "compare-request.json").write_text(json.dumps(request), encoding="utf-8")
    result = run(repo, ["python3", "/opt/ai-factory/compare.py", "/workspace/compare-request.json"])
    path = repo / "compare.json"
    assert path.is_file(), (result.stdout[-500:], result.stderr[-500:])
    outcome = json.loads(path.read_text(encoding="utf-8"))["pairs"]["p"]
    assert "error" not in outcome, outcome
    return outcome  # type: ignore[no-any-return]


def test_two_stable_captures_of_the_same_page_are_pixel_identical(project: Path) -> None:
    first = capture(project, "one")
    second = capture(project, "two")
    outcome = compare(project, first, second)
    assert outcome["changed_pixels"] == 0 and outcome["changed_ratio"] == 0.0
    assert outcome["size_changed"] is False and (project / "diff.png").is_file()


def test_a_real_change_shows_up_with_a_region(project: Path) -> None:
    before = capture(project, "before")
    after = capture(project, "after", env={"BOX": "#cc3333"})
    outcome = compare(project, before, after)
    assert 0 < outcome["changed_ratio"] < 0.2
    assert outcome["boxes"] and outcome["bbox"] is not None


def test_the_old_behaviour_is_unchanged_without_the_new_fields(project: Path) -> None:
    request = {
        "start": ["node", "server.js"],
        "port": 3000,
        "ready_path": "/",
        "routes": [{"id": "r0", "route": "/"}],
        "viewports": [[375, 812]],
        "env": {},
        "out_dir": "/workspace/out-old",
        "start_timeout": 60,
        "page_timeout": 60,
    }
    (project / "old.json").write_text(json.dumps(request), encoding="utf-8")
    run(project, ["python3", "/opt/ai-factory/capture.py", "/workspace/old.json"])
    page = json.loads((project / "out-old" / "manifest.json").read_text())["pages"][0]
    assert page["status"] == 200 and "clipped" not in page and page["elements"]
