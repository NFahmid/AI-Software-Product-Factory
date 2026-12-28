"""The real DockerRunner and the shipped policy files, with a scripted Docker CLI (no Docker).

Proves the config cannot widen what runs: the existing ``validation`` command policy
refuses a disallowed command before any container is created.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox.config import SandboxSettings
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.validation_engine import (
    CheckStatus,
    CiFailureCategory,
    RunStatus,
    load_validation_config,
    parse_validation_config,
    run_validation,
)
from tests.sandbox.unit.conftest import FakeCli, FakeClock, Scenario

SHIPPED_POLICIES = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"
FIXTURE_CONFIGS = Path(__file__).resolve().parents[1] / "fixtures" / "validation_configs"


class MultiRunFakeCli(FakeCli):
    """``FakeCli`` models one container; a validation run creates several in a row."""

    def run(self, args, **kw):  # type: ignore[no-untyped-def]
        if list(args)[0] == "create":
            self.removed = self.killed = False
        return super().run(args, **kw)


class Harness:
    def __init__(self, root: Path, scenario: Scenario | None = None) -> None:
        clock = FakeClock()
        self.cli = MultiRunFakeCli(scenario or Scenario(exit_after=1), clock)
        engine = PolicyEngine.from_directory(SHIPPED_POLICIES, workspace_root=root)
        settings = SandboxSettings(  # type: ignore[call-arg]
            _env_file=None, factory_workspace_root=str(root)
        )
        self.runner = DockerRunner(engine, cli=self.cli, clock=clock, settings=settings)
        self.workspace = root / "wf-1" / "run-1" / "repo"
        (self.workspace / "packages" / "web").mkdir(parents=True)

    def creates(self) -> int:
        return self.cli.ops().count("create")


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    root = tmp_path / "ws-root"
    root.mkdir()
    return Harness(root)


@pytest.mark.parametrize(
    "command",
    [
        "curl http://example.com",
        "wget http://example.com",
        "bash install.sh",
        "sh run.sh",
        "docker ps",
        "sudo npm test",
        "git push origin main",
        "rm -rf /",
        "ruby script.rb",  # simply not on the validation allowlist
        "./script.sh",  # a path, not a bare executable name
        "/usr/bin/env python",
    ],
)
def test_a_disallowed_command_is_rejected_and_no_container_is_created(harness, command):
    config = parse_validation_config(f"checks:\n  - {{name: bad, command: '{command}'}}\n")
    result = run_validation(harness.workspace, config, harness.runner)

    check = result.checks[0]
    assert check.status is CheckStatus.REJECTED, check
    assert check.failure_category is CiFailureCategory.POLICY_VIOLATION
    assert "refused by policy" in (check.failure_reason or "")
    assert result.status is RunStatus.FAILED
    assert harness.creates() == 0
    assert "start" not in harness.cli.ops()


def test_a_rejected_check_does_not_prevent_later_allowed_checks(harness):
    config = parse_validation_config(
        "checks:\n  - {name: bad, command: curl evil}\n  - {name: lint, command: npm run lint}\n"
    )
    result = run_validation(harness.workspace, config, harness.runner)
    assert [c.status for c in result.checks] == [CheckStatus.REJECTED, CheckStatus.PASSED]
    assert harness.creates() == 1


def test_allowed_commands_reach_the_sandbox_with_the_safe_defaults(harness):
    config = parse_validation_config(
        "checks:\n"
        "  - {name: lint, command: npm run lint, working_directory: packages/web}\n"
        "  - {name: test, command: pytest -q, timeout_seconds: 42}\n"
    )
    result = run_validation(harness.workspace, config, harness.runner)
    assert result.status is RunStatus.PASSED

    creates = [args for op, args in harness.cli.calls if op == "create"]
    assert len(creates) == 2
    first, second = creates
    assert first[first.index("--workdir") + 1] == "/workspace/packages/web"
    assert second[second.index("--workdir") + 1] == "/workspace"
    for create in creates:
        assert create[create.index("--network") + 1] == "none"
        assert "--read-only" in create and create[create.index("--cap-drop") + 1] == "ALL"
    assert first[-3:] == ["npm", "run", "lint"]


def test_a_timeout_above_the_policy_ceiling_is_rejected_by_the_sandbox(harness):
    config = parse_validation_config(
        "checks:\n  - {name: slow, command: npm test, timeout_seconds: 3600}\n"
    )
    result = run_validation(harness.workspace, config, harness.runner)
    assert result.checks[0].status is CheckStatus.REJECTED
    assert "timeout" in (result.checks[0].failure_reason or "")
    assert harness.creates() == 0


def test_a_slow_command_is_killed_at_its_configured_timeout(tmp_path):
    root = tmp_path / "ws-root"
    root.mkdir()
    harness = Harness(root, Scenario(exit_after=None))  # the command never exits
    config = parse_validation_config(
        "checks:\n  - {name: hang, command: npm test, timeout_seconds: 5}\n"
    )
    result = run_validation(harness.workspace, config, harness.runner)

    check = result.checks[0]
    assert check.status is CheckStatus.TIMED_OUT
    assert "kill" in harness.cli.ops()
    assert result.status is RunStatus.FAILED


def test_a_workspace_outside_the_factory_root_is_refused(harness, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    config = parse_validation_config("checks:\n  - {name: lint, command: npm run lint}\n")
    result = run_validation(outside, config, harness.runner)
    assert result.checks[0].status is CheckStatus.REJECTED
    assert harness.creates() == 0


def test_a_missing_working_directory_is_refused_before_any_container(harness):
    config = parse_validation_config(
        "checks:\n  - {name: lint, command: npm run lint, working_directory: nope}\n"
    )
    result = run_validation(harness.workspace, config, harness.runner)
    assert result.checks[0].status is CheckStatus.REJECTED
    assert "workdir" in (result.checks[0].failure_reason or "")
    assert harness.creates() == 0


def test_the_example_bookreader_config_only_uses_allowed_executables():
    """Every executable in the example check list is on the validation allowlist."""
    engine = PolicyEngine.from_directory(
        SHIPPED_POLICIES, workspace_root=Path("/tmp/ai-factory-test-root")
    )
    for check in load_validation_config(
        "bookreader/bookreader-web", config_dir=FIXTURE_CONFIGS
    ).checks:
        engine.check_command(check.argv, context="validation")  # raises on denial


def test_the_default_runner_is_built_from_the_shipped_policy_without_docker():
    from gtaf_factory.validation_engine.runner import build_default_runner

    runner = build_default_runner()
    assert runner.engine.directory.name == "policies"
    assert runner.policy.network_mode.value == "none"
