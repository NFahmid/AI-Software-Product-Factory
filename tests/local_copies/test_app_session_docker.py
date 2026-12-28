"""``AppSession`` on the real runner: a small Node server in a local copy, reached through the
gateway on 127.0.0.1, a host edit seen live, and both containers gone after ``stop()``.

The same prerequisites as ``tests/sandbox/preview/test_gateway_docker.py`` (Docker, the preview
image and the gateway image); skipped otherwise. Dependencies are pre-seeded (an empty
``node_modules`` and its install record) so no registry is needed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gtaf_factory.orchestrator.local_copies.app_session import (
    INSTALL_STATE_FILE,
    AppSession,
    SessionState,
    manifest_hash,
)
from gtaf_factory.sandbox.docker_runner import DockerRunner
from tests.sandbox.preview.test_gateway_docker import IMAGE, docker, fetch, stack  # noqa: F401
from gtaf_factory.validation_engine.config import PreviewConfig

pytestmark = pytest.mark.docker


def test_a_session_serves_a_copy_and_leaves_nothing_behind(stack) -> None:  # noqa: F811
    runner: DockerRunner = stack["runner"]
    repo: Path = stack["repo"]
    (repo / "node_modules").mkdir()
    (repo.parent / ".private" / INSTALL_STATE_FILE).write_text(
        json.dumps({"manifests": manifest_hash(repo)}), encoding="utf-8"
    )
    quarantined: list[str] = []
    session = AppSession(
        runner=runner,
        image=IMAGE,
        config=PreviewConfig(start="node server.js", port=3000, ready_path="/"),
        repo=repo,
        state_dir=repo.parent / ".private",
        workflow_id="app-it",
        on_quarantine=quarantined.append,
        start_timeout=90,
    )
    try:
        status = session.start()
        assert status.state is SessionState.RUNNING, status.reason
        assert status.url is not None and status.url.startswith("http://127.0.0.1:")
        port = int(status.url.rsplit(":", 1)[1].split("/")[0])
        assert fetch(port) == "version-1"
        (repo / "message.txt").write_text("version-2", encoding="utf-8")
        assert fetch(port) == "version-2"
        names = docker("ps", "-a", "--filter", "name=ai-factory-app-it-", "--format", "{{.Names}}")
        assert len(names.stdout.split()) == 2  # the app and its gateway
    finally:
        final = session.stop("test over")
    assert final.state is SessionState.STOPPED and quarantined == []
    left = docker("ps", "-a", "--filter", "name=ai-factory-app-it-", "--format", "{{.Names}}")
    assert left.stdout.strip() == ""
    # the host can run git in the copy as before
    done = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0
    assert ".ai-factory-preview" not in done.stdout
