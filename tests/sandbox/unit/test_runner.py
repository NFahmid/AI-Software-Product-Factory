"""DockerRunner logic against a scripted fake CLI (no Docker)."""

from __future__ import annotations

import json

import pytest
from pydantic import SecretStr

from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory, docker_failure
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode, SandboxPolicy
from tests.sandbox.unit.conftest import (
    ENGINE,
    IMAGE_ID,
    SECRET,
    FakeCli,
    Scenario,
    make_spec,
    settings_from,
)


def runner_for(policy, scenario, clock, sink, **kw):
    """Runner governed by the fixture policy engine, tightened to ``policy``'s values."""
    cli = FakeCli(scenario, clock)
    runner = DockerRunner(
        ENGINE, audit_sink=sink, cli=cli, clock=clock, settings=settings_from(policy), **kw
    )
    return runner, cli


def expect(category, fn, *a, **kw) -> SandboxError:
    with pytest.raises(SandboxError) as exc:
        fn(*a, **kw)
    assert exc.value.category is category, exc.value
    return exc.value


# ----- statuses ---------------------------------------------------------------------------


def test_completed(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(exit_after=2), clock, sink)
    result = runner.run(make_spec(workspace))
    assert result.status is SandboxStatus.COMPLETED and result.exit_code == 0
    assert result.failure_category is None
    assert result.container_removed and result.image_id == IMAGE_ID
    assert result.container_id == "0123456789ab"
    assert result.network_mode is NetworkMode.NONE and result.git_read_only is True
    assert result.integrity is not None and result.integrity.clean
    assert cli.ops()[:3] == ["image inspect", "create", "start"]
    assert cli.ops()[-2:] == ["rm", "inspect"]
    assert "kill" not in cli.ops()
    assert sink.types() == ["sandbox.started", "sandbox.completed", "sandbox.container_removed"]
    assert all(e.actor_id == "docker_sandbox" and e.actor_type == "system" for e in sink.events)


def test_failed(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(exit_code=3), clock, sink)
    result = runner.run(make_spec(workspace))
    assert result.status is SandboxStatus.FAILED and result.exit_code == 3
    assert result.failure_category == "COMMAND_FAILED"
    assert "sandbox.failed" in sink.types()


def test_timeout_kills_and_is_reported(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(exit_after=None), clock, sink)
    result = runner.run(make_spec(workspace, timeout_seconds=5))
    assert result.status is SandboxStatus.TIMED_OUT and result.timed_out
    assert result.failure_category == "TIMEOUT"
    assert "kill" in cli.ops() and cli.wait is not None and cli.wait.closed
    assert 5 <= result.duration_seconds < 7
    assert result.container_removed
    assert "sandbox.timed_out" in sink.types()


def test_oom(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(exit_code=137, oom=True), clock, sink)
    result = runner.run(make_spec(workspace))
    assert result.status is SandboxStatus.OOM_KILLED and result.oom_killed
    assert "sandbox.oom_killed" in sink.types()


def test_exit_137_without_oom_flag_is_plain_failure(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(exit_code=137, oom=False), clock, sink)
    assert runner.run(make_spec(workspace)).status is SandboxStatus.FAILED


def test_disk_watchdog_kills(workspace, root, clock, sink):
    policy = SandboxPolicy(
        workspace_root=root, max_workspace_bytes=10_000, watchdog_interval_seconds=2
    )
    grow = {"done": False}

    def on_poll():
        if clock.now >= 1003 and not grow["done"]:
            (workspace / "big.bin").write_bytes(b"x" * 50_000)
            grow["done"] = True

    runner, cli = runner_for(policy, Scenario(exit_after=None, on_poll=on_poll), clock, sink)
    result = runner.run(make_spec(workspace, timeout_seconds=60))
    assert result.status is SandboxStatus.DISK_LIMIT_EXCEEDED
    assert result.failure_category == "DISK_LIMIT_EXCEEDED"
    assert "kill" in cli.ops() and result.duration_seconds < 10
    assert "sandbox.disk_limit_exceeded" in sink.types()


def test_disk_limit_checked_after_fast_exit(workspace, root, clock, sink):
    policy = SandboxPolicy(workspace_root=root, max_workspace_bytes=10_000)

    def on_poll():
        (workspace / "big.bin").write_bytes(b"x" * 50_000)

    runner, cli = runner_for(policy, Scenario(exit_after=0.5, on_poll=on_poll), clock, sink)
    result = runner.run(make_spec(workspace))
    assert result.status is SandboxStatus.DISK_LIMIT_EXCEEDED
    assert "kill" not in cli.ops()


def test_precedence_timeout_over_oom(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(exit_after=None, oom=True), clock, sink)
    assert runner.run(make_spec(workspace, timeout_seconds=3)).status is SandboxStatus.TIMED_OUT


def test_precedence_disk_over_oom(workspace, root, clock, sink):
    policy = SandboxPolicy(workspace_root=root, max_workspace_bytes=10_000)
    (workspace / "big.bin").write_bytes(b"x" * 50_000)
    runner, _ = runner_for(policy, Scenario(exit_code=137, oom=True), clock, sink)
    assert runner.run(make_spec(workspace)).status is SandboxStatus.DISK_LIMIT_EXCEEDED


def test_precedence_oom_over_failed(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(exit_code=1, oom=True), clock, sink)
    assert runner.run(make_spec(workspace)).status is SandboxStatus.OOM_KILLED


# ----- cleanup is unconditional ---------------------------------------------------------


@pytest.mark.parametrize("failing", ["create", "start", "wait", "logs", "inspect"])
def test_rm_runs_in_finally_when_a_step_raises(workspace, policy, clock, sink, failing):
    scenario = Scenario(fail={failing: docker_failure(f"{failing} broke")})
    runner, cli = runner_for(policy, scenario, clock, sink)
    with pytest.raises(SandboxError) as exc:
        runner.run(make_spec(workspace))
    assert exc.value.category in {SandboxFailureCategory.DOCKER_FAILURE}
    assert "rm" in cli.ops()
    assert "sandbox.failed" in sink.types() and "sandbox.container_removed" in sink.types()


def test_rm_runs_on_keyboard_interrupt(workspace, policy, clock, sink):
    def on_poll():
        raise KeyboardInterrupt

    runner, cli = runner_for(policy, Scenario(exit_after=None, on_poll=on_poll), clock, sink)
    with pytest.raises(KeyboardInterrupt):
        runner.run(make_spec(workspace))
    assert "rm" in cli.ops() and cli.removed


def test_removal_failure_raises_with_container_name(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(remove_fails=True), clock, sink)
    err = expect(SandboxFailureCategory.DOCKER_FAILURE, runner.run, make_spec(workspace))
    assert err.details["container"].startswith("ai-factory-wf-1-run-1-")
    removed_events = [e for e in sink.events if e.event_type == "sandbox.container_removed"]
    assert removed_events and removed_events[0].metadata["removed"] is False


def test_removal_is_verified(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(survives_remove=True), clock, sink)
    err = expect(SandboxFailureCategory.DOCKER_FAILURE, runner.run, make_spec(workspace))
    assert "could not be removed" in err.message


def test_unexpected_exceptions_are_wrapped(workspace, policy, clock, sink, monkeypatch):
    import gtaf_factory.sandbox.docker_runner as mod

    monkeypatch.setattr(mod, "check_workspace", lambda *a, **k: 1 / 0)
    runner, cli = runner_for(policy, Scenario(), clock, sink)
    err = expect(SandboxFailureCategory.DOCKER_FAILURE, runner.run, make_spec(workspace))
    assert "ZeroDivisionError" in err.message and err.__cause__ is None
    assert "rm" in cli.ops()


# ----- validation happens before any container exists ------------------------------------


@pytest.mark.parametrize(
    ("override", "scenario", "category"),
    [
        ({"env": {"GITLAB_WRITE_TOKEN": "x"}}, Scenario(), "POLICY_VIOLATION"),
        ({"secret_env": {"OPENROUTER_API_KEY": SecretStr(SECRET)}}, Scenario(), "POLICY_VIOLATION"),
        ({"image": "ubuntu:24.04"}, Scenario(), "POLICY_VIOLATION"),
        ({"timeout_seconds": 10_000}, Scenario(), "POLICY_VIOLATION"),
        ({"network_mode": NetworkMode.BRIDGE}, Scenario(), "POLICY_VIOLATION"),
        (
            {"network_mode": NetworkMode.PROXY},
            Scenario(network={"Internal": False}),
            "POLICY_VIOLATION",
        ),
        ({}, Scenario(image_present=False), "IMAGE_NOT_FOUND"),
        ({}, Scenario(image_labelled=False), "IMAGE_NOT_FOUND"),
    ],
)
def test_rejections_happen_before_create(
    workspace, policy, clock, sink, override, scenario, category
):
    runner, cli = runner_for(policy, scenario, clock, sink)
    with pytest.raises(SandboxError) as exc:
        runner.run(make_spec(workspace, **override))
    assert exc.value.category.value == category
    assert "create" not in cli.ops() and "start" not in cli.ops()
    if category == "POLICY_VIOLATION":
        assert sink.types() == ["sandbox.policy_violation"]


def test_command_validator_runs(workspace, policy, clock, sink):
    def only_pytest(cmd):
        if cmd[0] != "pytest":
            raise ValueError("only pytest is allowed")

    runner, cli = runner_for(policy, Scenario(), clock, sink)
    expect(
        SandboxFailureCategory.POLICY_VIOLATION,
        runner.run,
        make_spec(workspace, command=["rm", "-rf", "/"], command_validator=only_pytest),
    )
    assert "create" not in cli.ops()
    runner.run(make_spec(workspace, command=["pytest", "-q"], command_validator=only_pytest))


def test_workspace_outside_root_rejected(tmp_path, policy, clock, sink):
    outside = tmp_path / "outside"
    outside.mkdir()
    runner, cli = runner_for(policy, Scenario(), clock, sink)
    expect(SandboxFailureCategory.POLICY_VIOLATION, runner.run, make_spec(outside))
    assert "create" not in cli.ops()


# ----- secrets ----------------------------------------------------------------------------


def test_secrets_only_in_create_env_never_in_argv(workspace, root, clock, sink):
    policy = SandboxPolicy(
        workspace_root=root, allowed_secret_env_names=frozenset({"OPENROUTER_API_KEY"})
    )
    scenario = Scenario(stdout=f"key is {SECRET}\n", stderr=f"err {SECRET}\n")
    runner, cli = runner_for(policy, scenario, clock, sink)
    runner.run(make_spec(workspace, secret_env={"OPENROUTER_API_KEY": SecretStr(SECRET)}))
    for _op, args in cli.calls:
        assert all(SECRET not in a for a in args)
    create_args = next(a for op, a in cli.calls if op == "create")
    assert "OPENROUTER_API_KEY" in create_args
    with_secrets = [op for op, env in cli.secret_envs if env]
    assert with_secrets == ["create"]
    events = json.dumps([e.model_dump(mode="json") for e in sink.events])
    assert SECRET not in events


def test_secret_registered_before_anything_so_errors_are_redacted(workspace, policy, clock, sink):
    scenario = Scenario(fail={"create": docker_failure(f"boom {SECRET}")})
    allow = SandboxPolicy(
        workspace_root=policy.workspace_root,
        allowed_secret_env_names=frozenset({"OPENROUTER_API_KEY"}),
    )
    runner, _ = runner_for(allow, scenario, clock, sink)
    with pytest.raises(SandboxError) as exc:
        runner.run(make_spec(workspace, secret_env={"OPENROUTER_API_KEY": SecretStr(SECRET)}))
    # The fake raised before redaction could see the value, but the audit trail must be clean.
    events = json.dumps([e.model_dump(mode="json") for e in sink.events])
    assert SECRET not in events
    assert exc.value is not None


def test_events_never_contain_full_output(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(stdout="X" * 5000), clock, sink)
    runner.run(make_spec(workspace))
    assert "XXXXXXXXXX" not in json.dumps([e.model_dump(mode="json") for e in sink.events])


# ----- network / misc ---------------------------------------------------------------------


def test_proxy_mode_result(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(), clock, sink)
    result = runner.run(make_spec(workspace, network_mode=NetworkMode.PROXY))
    assert result.network_mode is NetworkMode.PROXY
    create_args = next(a for op, a in cli.calls if op == "create")
    assert "HTTPS_PROXY=http://ai-factory-egress-proxy:8888" in create_args


def test_bridge_recorded_in_audit(workspace, root, clock, sink):
    policy = SandboxPolicy(workspace_root=root, allow_bridge_network=True)
    runner, _ = runner_for(policy, Scenario(), clock, sink)
    result = runner.run(make_spec(workspace, network_mode=NetworkMode.BRIDGE))
    assert result.network_mode is NetworkMode.BRIDGE
    started = next(e for e in sink.events if e.event_type == "sandbox.started")
    assert started.metadata["unrestricted_egress"] is True


def test_git_read_only_relaxed_when_requested(workspace, policy, clock, sink):
    runner, cli = runner_for(policy, Scenario(), clock, sink)
    result = runner.run(make_spec(workspace, git_read_only=False))
    assert result.git_read_only is False
    create_args = next(a for op, a in cli.calls if op == "create")
    assert not any("/workspace/.git" in a for a in create_args)


def test_truncation_flags_are_passed_through(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(stdout="tail", stdout_truncated=True), clock, sink)
    result = runner.run(make_spec(workspace))
    assert result.stdout == "tail" and result.stdout_truncated and not result.stderr_truncated


def test_runner_does_not_delete_workspace(workspace, policy, clock, sink):
    runner, _ = runner_for(policy, Scenario(), clock, sink)
    runner.run(make_spec(workspace))
    assert (workspace / "README.md").exists()


def test_reap_on_start(policy, clock, sink, monkeypatch):
    import gtaf_factory.sandbox.docker_runner as mod

    seen = {}
    monkeypatch.setattr(
        mod,
        "reap_orphaned_containers",
        lambda cli, older, audit: seen.setdefault("older", older) and [],
    )
    runner, _ = runner_for(policy, Scenario(), clock, sink, reap_on_start=True)
    assert seen["older"] == runner.policy.effective_timeout_ceiling + 300
