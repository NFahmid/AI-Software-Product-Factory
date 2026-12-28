"""Fixtures for sandbox unit tests: a scripted fake docker CLI and a fake clock."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.integrations.gitlab.audit import AuditEvent
from gtaf_factory.integrations.gitlab.redaction import default_redactor
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_cli import BoundedLogs, CliResult
from gtaf_factory.sandbox.errors import SandboxError, docker_failure
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import SandboxPolicy
from tests.policy_support import make_engine

ENGINE = make_engine()

SECRET = "sk-or-canary-SECRET-VALUE-1234567890"
IMAGE_ID = "sha256:" + "ab" * 32


@pytest.fixture(autouse=True)
def _reset_redactor():
    default_redactor.clear()
    yield
    default_redactor.clear()


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Scenario:
    exit_after: float | None = 1.0  # seconds until the command exits; None = never
    exit_code: int = 0
    oom: bool = False
    stdout: str = "out\n"
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    image_present: bool = True
    image_labelled: bool = True
    network: dict[str, Any] | None = field(default_factory=lambda: {"Internal": True})
    fail: dict[str, SandboxError] = field(default_factory=dict)
    remove_fails: bool = False
    survives_remove: bool = False
    on_poll: Any = None  # callable invoked on every poll (e.g. to grow the workspace)
    gateway_image_labelled: bool = True
    # What ``docker inspect`` reports for the published gateway port.
    published: dict[str, Any] | None = field(
        default_factory=lambda: {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "49321"}]}
    )
    egress_network: dict[str, Any] | None = field(default_factory=lambda: {"Internal": False})
    cache_label: str | None = None  # the image's ``ai-factory.sandbox.cache`` label


class FakeWait:
    def __init__(self, cli: FakeCli) -> None:
        self.cli = cli
        self.closed = False

    def poll(self, timeout: float) -> int | None:
        cli = self.cli
        if cli.scenario.on_poll:
            cli.scenario.on_poll()
        if cli.killed:
            return 137
        exit_at = (
            cli.started_at + cli.scenario.exit_after
            if cli.scenario.exit_after is not None
            else None
        )
        if exit_at is not None and cli.clock.now + timeout >= exit_at:
            cli.clock.now = max(cli.clock.now, exit_at)
            return cli.scenario.exit_code
        cli.clock.now += timeout
        return None

    def close(self) -> None:
        self.closed = True


class FakeCli:
    def __init__(self, scenario: Scenario, clock: FakeClock) -> None:
        self.scenario = scenario
        self.clock = clock
        self.calls: list[tuple[str, list[str]]] = []
        self.secret_envs: list[tuple[str, dict[str, Any]]] = []
        self.killed = False
        self.removed = False
        self.created = False
        self.started_at = 0.0
        self.wait: FakeWait | None = None

    def _maybe_fail(self, op: str) -> None:
        if op in self.scenario.fail:
            raise self.scenario.fail[op]

    def run(self, args, *, check=True, timeout=None, secret_env=None) -> CliResult:
        args = list(args)
        self.calls.append((args[0], args))
        self.secret_envs.append((args[0], dict(secret_env or {})))
        self._maybe_fail(args[0])
        if args[0] == "create":
            self.created = True
            return CliResult(0, "0123456789abcdef" * 4 + "\n", "", 0.1)
        if args[0] == "start":
            self.started_at = self.clock.now
        return CliResult(0, "", "", 0.01)

    def start_wait(self, container: str) -> FakeWait:
        self.calls.append(("wait", [container]))
        self._maybe_fail("wait")
        self.wait = FakeWait(self)
        return self.wait

    def logs(self, container: str, max_bytes: int) -> BoundedLogs:
        self.calls.append(("logs", [container]))
        self._maybe_fail("logs")
        s = self.scenario
        return BoundedLogs(s.stdout, s.stderr, s.stdout_truncated, s.stderr_truncated)

    def inspect_container(self, name: str) -> dict[str, Any] | None:
        self.calls.append(("inspect", [name]))
        self._maybe_fail("inspect")
        if self.removed and not self.scenario.survives_remove:
            return None
        if not self.created:
            return None
        code = 137 if self.killed else self.scenario.exit_code
        return {
            "State": {"ExitCode": code, "OOMKilled": self.scenario.oom, "Running": not self.killed},
            "NetworkSettings": {"Ports": self.scenario.published},
        }

    def inspect_image(self, image: str) -> dict[str, Any] | None:
        self.calls.append(("image inspect", [image]))
        if not self.scenario.image_present:
            return None
        if image.startswith("ai-factory-preview-gateway:"):
            gateway = self.scenario.gateway_image_labelled
            labels = {"ai-factory.preview-gateway.image": "true"} if gateway else {}
            return {"Id": IMAGE_ID, "Config": {"Labels": labels}}
        labels = {"ai-factory.sandbox.image": "true"} if self.scenario.image_labelled else {}
        if self.scenario.cache_label is not None:
            labels["ai-factory.sandbox.cache"] = self.scenario.cache_label
        return {"Id": IMAGE_ID, "Config": {"Labels": labels}}

    def inspect_network(self, name: str) -> dict[str, Any] | None:
        self.calls.append(("network inspect", [name]))
        if name == "ai-factory-preview-gateway-egress":
            return self.scenario.egress_network
        return self.scenario.network

    def create_gateway(self, args) -> CliResult:
        args = list(args)
        self.calls.append(("create_gateway", args))
        self._maybe_fail("create_gateway")
        self.created = True
        return CliResult(0, "fedcba9876543210" * 4 + "\n", "", 0.1)

    def stop(self, name: str, timeout_seconds: int = 5) -> None:
        self.calls.append(("stop", [name]))

    def kill(self, name: str) -> None:
        self.calls.append(("kill", [name]))
        self.killed = True

    def remove(self, name: str) -> None:
        self.calls.append(("rm", ["rm", "-f", "-v", name]))
        if self.scenario.remove_fails:
            raise docker_failure("docker rm failed", container=name)
        self.removed = True

    def list_labelled(self, label: str) -> list[dict[str, str]]:
        return []

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


def settings_from(policy: SandboxPolicy) -> SandboxSettings:
    """The deployment settings that tighten the policy files to ``policy``'s values."""
    return SandboxSettings(  # type: ignore[call-arg]
        _env_file=None,
        factory_workspace_root=str(policy.workspace_root),
        sandbox_watchdog_interval_seconds=policy.watchdog_interval_seconds,
        sandbox_max_workspace_bytes=policy.max_workspace_bytes,
        sandbox_allow_bridge_network=policy.allow_bridge_network,
        sandbox_allowed_secret_env_names=",".join(sorted(policy.allowed_secret_env_names))
        or "NONE",
    )


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def emit(self, event: AuditEvent) -> None:
        self.events.append(event)

    def types(self) -> list[str]:
        return [e.event_type for e in self.events]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "ws-root"
    r.mkdir()
    return r


@pytest.fixture
def workspace(root: Path) -> Path:
    ws = root / "wf-1" / "run-1" / "repo"
    ws.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    (ws / "README.md").write_text("hello\n")
    return ws


@pytest.fixture
def policy(root: Path) -> SandboxPolicy:
    return SandboxPolicy(workspace_root=root, watchdog_interval_seconds=2.0)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


def allow_any_command(argv: list[str]) -> None:
    """Explicit opt-out of the policy's command check: these tests exercise the runner's
    mechanics, not the command policy (covered in tests/policy and tests/security)."""


def make_spec(workspace: Path, **overrides: Any) -> SandboxSpec:
    values: dict[str, Any] = {
        "workflow_id": "wf-1",
        "run_id": "run-1",
        "workspace_path": workspace,
        "command": ["sh", "-c", "echo hi"],
        "command_validator": allow_any_command,
    }
    values.update(overrides)
    return SandboxSpec(**values)
