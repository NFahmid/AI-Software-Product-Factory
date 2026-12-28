"""Real-Docker fixtures. Every test is skipped if the daemon or the image is missing."""

from __future__ import annotations

import shutil
import stat
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.integrations.gitlab.audit import AuditEvent
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_cli import DockerCli
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.models import SandboxResult, SandboxSpec
from gtaf_factory.sandbox.policies import CONTAINER_LABEL, DEFAULT_IMAGE
from gtaf_factory.sandbox.reaper import reap_orphaned_containers

# The shipped policy (policies/), exactly as production loads it.
SHIPPED_POLICY = PolicyEngine.from_directory(
    Path(__file__).resolve().parents[3] / "gtaf_factory" / "policies"
)


class _RootOnly(BaseSettings):
    """Reads only FACTORY_WORKSPACE_ROOT (shared with the GitLab integration)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    factory_workspace_root: str = "/tmp/ai-factory-workspaces"


def _docker_ok() -> str | None:
    try:
        done = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "docker CLI not available"
    if done.returncode != 0:
        return "docker daemon not reachable"
    image = subprocess.run(
        ["docker", "image", "inspect", DEFAULT_IMAGE], capture_output=True, timeout=30
    )
    if image.returncode != 0:
        return f"sandbox image {DEFAULT_IMAGE} not built (run sandbox/build_image.sh)"
    return None


@pytest.fixture(scope="session")
def docker_available() -> None:
    reason = _docker_ok()
    if reason:
        pytest.skip(reason)


def labelled_containers() -> list[str]:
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
    )
    return [line for line in done.stdout.splitlines() if line.strip()]


@pytest.fixture(scope="session", autouse=True)
def _session_sweep() -> Iterator[None]:
    yield
    if _docker_ok() is None:
        reap_orphaned_containers(DockerCli(), older_than_seconds=0)


@pytest.fixture(autouse=True)
def _no_container_left_behind(request: pytest.FixtureRequest) -> Iterator[None]:
    yield
    if _docker_ok() is None and "docker_available" in request.fixturenames:
        leftovers = labelled_containers()
        assert leftovers == [], f"sandbox containers left behind: {leftovers}"


@pytest.fixture(scope="session")
def factory_root() -> Path:
    root = Path(_RootOnly().factory_workspace_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _force_rmtree(path: Path) -> None:
    def onerror(func: Any, p: str, _exc: Any) -> None:
        Path(p).chmod(stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        func(p)

    shutil.rmtree(path, onerror=onerror)


@pytest.fixture
def workspace(factory_root: Path, docker_available: None) -> Iterator[Path]:
    """A throwaway git repository under FACTORY_WORKSPACE_ROOT."""
    wf_dir = factory_root / f"sbx-it-{uuid.uuid4().hex[:10]}"
    repo = wf_dir / "run" / "repo"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("hello sandbox\n")
    (repo / "app.py").write_text("print('app')\n")
    yield repo
    _force_rmtree(wf_dir)


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)


class RecordingCli(DockerCli):
    """Real CLI that also records every argv it executes (for secret-leak checks)."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.argvs: list[list[str]] = []

    def run(self, args, **kw):  # type: ignore[no-untyped-def,override]
        self.argvs.append(list(args))
        return super().run(args, **kw)


@pytest.fixture
def run_sandbox(factory_root: Path, workspace: Path):
    """Run a command; returns (result, sink, cli)."""

    def _run(
        command: list[str],
        *,
        policy_kw: dict[str, Any] | None = None,
        cli: DockerCli | None = None,
        **spec_kw: Any,
    ) -> tuple[SandboxResult, RecordingSink, DockerCli]:
        # Deployment settings that tighten the shipped policy for this test.
        kw = dict(policy_kw or {})
        secrets = kw.pop("allowed_secret_env_names", frozenset())
        settings = SandboxSettings(  # type: ignore[call-arg]
            _env_file=None,
            factory_workspace_root=str(factory_root),
            sandbox_allowed_secret_env_names=",".join(sorted(secrets)) or "NONE",
            **{f"sandbox_{key}": value for key, value in kw.items()},
        )
        sink = RecordingSink()
        the_cli = cli or RecordingCli(timeout_seconds=SHIPPED_POLICY.timeout_for("docker_cli"))
        runner = DockerRunner(SHIPPED_POLICY, audit_sink=sink, cli=the_cli, settings=settings)
        # Containment tests model an attacker who already runs arbitrary code inside
        # the container (the coding agent's own shell), so they explicitly opt out of
        # the command policy, which only governs commands the factory itself launches.
        spec_kw.setdefault("command_validator", lambda argv: None)
        spec = SandboxSpec(
            workflow_id="it-wf",
            run_id=uuid.uuid4().hex[:8],
            workspace_path=workspace,
            command=command,
            **spec_kw,
        )
        return runner.run(spec), sink, the_cli

    return _run
