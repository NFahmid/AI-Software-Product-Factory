"""The real sandbox and the real OpenCode accept the attached files. No model is called: the
container has no network, so a run that got past reading its files fails to reach the API.

Skipped without a Docker daemon and the sandbox image.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from gtaf_factory.agents.engineer.models import CodingAttachment, CodingStatus, FailureCategory
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.runtime import INSTRUCTIONS_DIR, SandboxRuntime
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.policies import NetworkMode
from tests.integrations.opencode.test_runtime import make_task
from tests.orchestrator.attachments.images import png
from tests.sandbox.integration.conftest import SHIPPED_POLICY, docker_available, factory_root

__all__ = ["docker_available", "factory_root"]  # fixtures

pytestmark = pytest.mark.docker


@pytest.fixture
def workspace(docker_available: None, factory_root: Path) -> Iterator[Path]:
    root = factory_root / f"attachments-it-{uuid.uuid4().hex[:8]}"
    repo = root / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    try:
        yield repo
    finally:
        shutil.rmtree(root, ignore_errors=True)


def attached(name: str, content: bytes) -> CodingAttachment:
    return CodingAttachment(
        filename=name, sha256=hashlib.sha256(content).hexdigest(), content=content
    )


def test_opencode_in_the_sandbox_reads_the_attached_files(
    workspace: Path, factory_root: Path
) -> None:
    runner = DockerRunner(
        SHIPPED_POLICY,
        cli=DockerCli(),
        settings=SandboxSettings(factory_workspace_root=str(factory_root)),
    )
    runtime = SandboxRuntime(
        runner,
        network_mode=NetworkMode.NONE,
        environ={"OPENROUTER_API_KEY": "sk-or-v1-" + "0" * 32},  # never sent anywhere
    )
    task = make_task(
        instructions="Say hi.",
        model="deepseek/deepseek-v4.1-flash",
        attachments=[attached("home.png", png(64)), attached("notes.md", b"Match the title.\n")],
    )

    result = OpenCodeHarness(runtime=runtime).run(task, workspace)

    output = result.stdout + result.stderr
    # A file OpenCode cannot find ends the run with "File not found" before any model call.
    assert "File not found" not in output, output[-800:]
    assert "Cannot connect to API" in output, output[-800:]
    assert result.status is not CodingStatus.SUCCESS
    assert result.failure_category in (FailureCategory.MODEL_FAILURE, FailureCategory.TIMEOUT)
    assert not (workspace / INSTRUCTIONS_DIR).exists() and result.changed_files == []
