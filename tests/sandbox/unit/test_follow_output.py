"""A run can be watched: the container's stdout lines reach ``on_output`` while it runs."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable

from gtaf_factory.factory_common.redaction import Redactor
from gtaf_factory.sandbox.docker_cli import LogFollower
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.models import SandboxStatus
from tests.sandbox.unit.conftest import ENGINE, FakeCli, Scenario, make_spec, settings_from


class FollowingCli(FakeCli):
    """A fake CLI that can follow the logs: it replays the scenario's stdout line by line."""

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(*args, **kwargs)
        self.follower_stopped = False

    def follow_logs(self, container: str, on_line: Callable[[str], None]):  # type: ignore[no-untyped-def]
        self.calls.append(("follow", [container]))
        for line in self.scenario.stdout.splitlines():
            on_line(line)
        cli = self

        class Handle:
            def stop(self) -> None:
                cli.follower_stopped = True

        return Handle()


def runner_with(policy, scenario, clock, sink, cli_type=FollowingCli):  # type: ignore[no-untyped-def]
    cli = cli_type(scenario, clock)
    runner = DockerRunner(
        ENGINE, audit_sink=sink, cli=cli, clock=clock, settings=settings_from(policy)
    )
    return runner, cli


def test_each_stdout_line_reaches_the_watcher_and_the_follower_is_stopped(
    workspace, policy, clock, sink
):
    seen: list[str] = []
    scenario = Scenario(exit_after=2, stdout="one\ntwo\n")
    runner, cli = runner_with(policy, scenario, clock, sink)

    result = runner.run(make_spec(workspace, on_output=seen.append))

    assert seen == ["one", "two"]
    assert cli.follower_stopped
    assert result.status is SandboxStatus.COMPLETED
    assert result.stdout == "one\ntwo\n"  # the bounded result is still complete
    assert cli.ops().index("follow") > cli.ops().index("start")


def test_nobody_watching_means_the_logs_are_not_followed(workspace, policy, clock, sink):
    runner, cli = runner_with(policy, Scenario(exit_after=2, stdout="x\n"), clock, sink)

    runner.run(make_spec(workspace))

    assert "follow" not in cli.ops()


def test_a_cli_that_cannot_follow_does_not_fail_the_run(workspace, policy, clock, sink):
    runner, cli = runner_with(policy, Scenario(exit_after=2), clock, sink, cli_type=FakeCli)

    result = runner.run(make_spec(workspace, on_output=lambda line: None))

    assert result.status is SandboxStatus.COMPLETED


def test_a_follower_that_fails_to_start_does_not_fail_the_run(workspace, policy, clock, sink):
    class Broken(FollowingCli):
        def follow_logs(self, container, on_line):  # type: ignore[no-untyped-def]
            raise RuntimeError("docker logs would not start")

    runner, cli = runner_with(policy, Scenario(exit_after=2), clock, sink, cli_type=Broken)

    result = runner.run(make_spec(workspace, on_output=lambda line: None))

    assert result.status is SandboxStatus.COMPLETED


# ----- the follower itself -----------------------------------------------------------------------


def child(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-I", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )


def test_the_follower_hands_over_redacted_lines_in_order() -> None:
    redactor = Redactor()
    redactor.register("hunter2-secret-value")
    seen: list[str] = []
    follower = LogFollower(
        child("print('first'); print('key=hunter2-secret-value'); print('last')"),
        seen.append,
        redactor,
    )

    follower.stop()

    assert seen[0] == "first" and seen[2] == "last"
    assert "hunter2-secret-value" not in seen[1]


def test_a_watcher_that_raises_does_not_stop_the_lines() -> None:
    seen: list[str] = []

    def callback(line: str) -> None:
        seen.append(line)
        raise RuntimeError("the screen is gone")

    follower = LogFollower(child("print('a'); print('b')"), callback, Redactor())
    follower.stop()

    assert seen == ["a", "b"]
