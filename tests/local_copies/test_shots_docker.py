"""Before/after screenshots with the real preview image, the real runner and a real Node page.

Needs Docker, the image ``ai-factory-preview:0.2.0`` and the preview proxy network; skipped
otherwise. A small project serves each ``pages/<route>.tsx`` file as HTML, so changing a page file
changes what the browser renders; the install step only has to succeed.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager  # noqa: E402
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig  # noqa: E402
from gtaf_factory.orchestrator.local_copies.shots import service as shot_module  # noqa: E402
from gtaf_factory.orchestrator.local_copies.shots.service import ShotService  # noqa: E402
from gtaf_factory.sandbox.config import SandboxSettings  # noqa: E402
from gtaf_factory.sandbox.docker_cli import DockerCli  # noqa: E402
from gtaf_factory.sandbox.docker_runner import DockerRunner  # noqa: E402
from gtaf_factory.sandbox.policies import CONTAINER_LABEL  # noqa: E402
from tests.local_copies.conftest import make_workflow  # noqa: E402
from tests.local_copies.support import BRANCH, HOST, Env  # noqa: E402
from tests.sandbox.integration.conftest import SHIPPED_POLICY, _RootOnly  # noqa: E402
from tests.sandbox.preview.test_image import IMAGE, _docker_problem  # noqa: E402
from gtaf_factory.validation_engine.config import PreviewConfig  # noqa: E402

pytestmark = pytest.mark.docker

SERVER = """const http = require("http");
const fs = require("fs");
http.createServer((req, res) => {
  const route = req.url.split("?")[0].replace(/^\\/+|\\/+$/g, "") || "index";
  const file = "pages/" + route + ".tsx";
  if (!/^[a-z0-9-]+$/.test(route) || !fs.existsSync(file)) {
    res.statusCode = 404;
    res.setHeader("Content-Type", "text/html");
    return res.end("<h1>Not found</h1>");
  }
  res.setHeader("Content-Type", "text/html; charset=utf-8");
  res.end("<!doctype html><body style=\\"margin:0\\">" + fs.readFileSync(file, "utf8") + "</body>");
}).listen(3000, "127.0.0.1");
"""
PAGE = '<div style="height:200px;background:{colour}">{name}</div>'
FILES = {
    "server.js": SERVER,
    "package.json": '{"name": "demo", "version": "1.0.0"}\n',
    "pages/index.tsx": PAGE.format(colour="#ffffff", name="home"),
    "pages/about.tsx": PAGE.format(colour="#ffffff", name="about"),
}
STYLE = {
    "ui_index": [
        {"path": "pages/about.tsx", "kind": "page", "imports": []},
        {"path": "pages/index.tsx", "kind": "page", "imports": []},
    ],
    "components": [],
}


class Recording:
    """The real runner, remembering which kind of run each call was."""

    def __init__(self, inner: DockerRunner) -> None:
        self.inner = inner
        self.calls: list[str] = []
        self.policy = getattr(inner, "policy", None)

    def run(self, spec: Any, *, context: str = "validation") -> Any:
        self.calls.append(spec.run_id.rsplit("-", 1)[0])
        return self.inner.run(spec, context=context)


def labelled() -> list[str]:
    done = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label={CONTAINER_LABEL}=true",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return [line for line in done.stdout.splitlines() if line.strip()]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[tuple[Env, Path]]:
    problem = _docker_problem()
    if problem:
        pytest.skip(problem)
    root = Path(_RootOnly().factory_workspace_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    ws_root = root / f"shots-it-{uuid.uuid4().hex[:8]}"
    ws_root.mkdir()
    env = Env(tmp_path, FILES, workspace_root=ws_root)
    yield env, ws_root

    def onerror(func: Any, path: str, _exc: Any) -> None:
        Path(path).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(path)

    shutil.rmtree(ws_root, onerror=onerror)


def test_a_real_page_change_gets_before_after_and_a_difference_image(
    world: tuple[Env, Path], db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, ws_root = world
    monkeypatch.setattr(shot_module, "pinned_style", lambda db, wf: STYLE)
    settings = SandboxSettings(  # type: ignore[call-arg]
        _env_file=None,
        factory_workspace_root=str(ws_root.parent),
        sandbox_proxy_network="ai-factory-preview-net",
        sandbox_proxy_url="http://ai-factory-preview-proxy:8888",
        sandbox_image_allowed_prefixes="ai-factory-preview:",
    )
    inner = DockerRunner(SHIPPED_POLICY, cli=DockerCli(timeout_seconds=120), settings=settings)
    runner = Recording(inner)
    copies = env.service(db)

    @contextmanager
    def session() -> Iterator[Session]:
        try:
            yield db
        finally:
            db.rollback()

    config = PreviewConfig(
        install="npm --version",
        start="node server.js",
        port=3000,
        viewports=[[375, 812]],
        capture_timeout_seconds=300,
        install_timeout_seconds=300,
    )
    service = ShotService(
        session,
        LocalCopyConfig(enabled=True, root=env.root),
        copies=copies,
        host=HOST,
        gitlab_for=lambda _c: env.gitlab,
        workspaces=WorkspaceManager(ws_root),
        runner=runner,  # type: ignore[arg-type]
        image=IMAGE,
        preview_config_for=lambda wf: config,
    )
    wf = make_workflow(db)
    base = env.remote_sha("main")
    assert copies.prepare(wf.workflow_id, env.identity, env.gitlab).status.value == "READY"
    red = PAGE.format(colour="#cc2222", name="about")
    sha = env.push_commit(BRANCH, "pages/about.tsx", red)
    first_sync = copies.sync_iteration(wf.workflow_id, env.run(1, sha, base), env.gitlab)
    assert first_sync.status.value == "SYNCED"
    copies.close()

    outcome = service.capture_iteration(wf.workflow_id, 1)

    assert outcome.status == "done", outcome.reason
    assert runner.calls == ["shots-install", "shots-after", "shots-before", "shots-compare"]
    (entry,) = outcome.manifest.entries  # type: ignore[union-attr]
    assert entry.route == "/about" and entry.state == "compared"
    assert entry.status_before == 200 and entry.status_after == 200
    assert entry.changed_ratio is not None and 0.2 < entry.changed_ratio < 0.3  # 200 of 812 rows
    assert entry.boxes and entry.boxes[0][:2] == [0, 0]
    folder = outcome.folder
    assert folder is not None and entry.before and entry.after and entry.diff
    for name in (entry.before, entry.after, entry.diff):
        with Image.open(folder / name) as image:
            assert image.format == "PNG" and image.size[0] == 375
    assert labelled() == []  # no container left behind

    # a second iteration of the same page: the baseline is cached, only "after" is rendered
    runner.calls.clear()
    blue = PAGE.format(colour="#2222cc", name="about")
    sha2 = env.push_commit(BRANCH, "pages/about.tsx", blue)
    copies.prepare(wf.workflow_id, env.identity, env.gitlab)
    second_sync = copies.sync_iteration(wf.workflow_id, env.run(2, sha2, base), env.gitlab)
    assert second_sync.status.value == "SYNCED"
    copies.close()
    again = service.capture_iteration(wf.workflow_id, 2)
    assert again.status == "done"
    assert runner.calls == ["shots-install", "shots-after", "shots-compare"]
    assert labelled() == []
