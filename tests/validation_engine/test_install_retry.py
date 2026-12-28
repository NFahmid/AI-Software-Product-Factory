"""An install check fetches packages over the network. A download that stalls says nothing about
the code under test, so a timed-out install is tried once more, and a failed install stops the run
(nothing after it can pass without the packages)."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.sandbox.models import SandboxResult, SandboxSpec, SandboxStatus
from gtaf_factory.validation_engine import parse_validation_config, run_validation
from gtaf_factory.validation_engine.runner import INSTALL_ATTEMPTS
from tests.validation_engine.support import FakeSandbox, sandbox_result

CONFIG = """
checks:
  - {name: install, command: flutter pub get, kind: install, network: proxy, stop_on_failure: true}
  - {name: analyze, command: flutter analyze --no-pub, kind: lint}
  - {name: test, command: flutter test --no-pub}
"""


class ScriptedInstall(FakeSandbox):
    """The install command answers from a queue, one outcome per attempt."""

    def __init__(self, install_outcomes: list[SandboxResult]) -> None:
        super().__init__()
        self.queue = list(install_outcomes)

    def run(self, spec: SandboxSpec, *, context: str = "validation") -> SandboxResult:
        self.specs.append(spec)
        return self.queue.pop(0)


def timed_out() -> SandboxResult:
    return sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137)


def test_a_stalled_install_is_tried_again_and_a_second_try_that_works_passes() -> None:
    config = parse_validation_config(CONFIG)
    install = ScriptedInstall([timed_out(), sandbox_result()])
    main = FakeSandbox()

    result = run_validation(Path("."), config, main, install_runner=install)

    assert result.status.value == "passed"
    assert len(install.specs) == 2
    assert install.specs[0].run_id != install.specs[1].run_id  # a new container, not a reuse
    assert main.commands == ["flutter analyze --no-pub", "flutter test --no-pub"]


def test_an_install_that_times_out_every_time_is_reported_with_the_number_of_tries() -> None:
    config = parse_validation_config(CONFIG)
    install = ScriptedInstall([timed_out() for _ in range(INSTALL_ATTEMPTS)])
    main = FakeSandbox()

    result = run_validation(Path("."), config, main, install_runner=install)

    first = result.checks[0]
    assert first.status.value == "timed_out"
    assert f"tried {INSTALL_ATTEMPTS} times" in (first.failure_reason or "")
    assert len(install.specs) == INSTALL_ATTEMPTS


def test_nothing_after_a_failed_install_runs_so_no_time_is_spent_on_missing_packages() -> None:
    config = parse_validation_config(CONFIG)
    install = ScriptedInstall([timed_out() for _ in range(INSTALL_ATTEMPTS)])
    main = FakeSandbox()

    result = run_validation(Path("."), config, main, install_runner=install)

    assert [c.status.value for c in result.checks] == ["timed_out", "skipped", "skipped"]
    assert main.specs == []


def test_an_install_that_fails_for_another_reason_is_not_retried() -> None:
    config = parse_validation_config(CONFIG)
    failing = sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="lock file out of date")
    install = ScriptedInstall([failing])

    result = run_validation(Path("."), config, FakeSandbox(), install_runner=install)

    assert result.checks[0].status.value == "failed"
    assert len(install.specs) == 1


def test_a_check_without_a_network_is_never_retried() -> None:
    config = parse_validation_config(
        "checks:\n  - {name: test, command: pytest, timeout_seconds: 30}\n"
    )
    sandbox = ScriptedInstall([timed_out(), timed_out()])

    run_validation(Path("."), config, sandbox)

    assert len(sandbox.specs) == 1


def failed() -> SandboxResult:
    return sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="could not resolve host")


def test_an_install_that_failed_while_the_machine_was_offline_waits_and_runs_again_for_free() -> (
    None
):
    config = parse_validation_config(CONFIG)
    # More failures than INSTALL_ATTEMPTS allows: the waits do not count against it.
    install = ScriptedInstall([failed(), failed(), timed_out(), sandbox_result()])
    waits: list[str] = []

    def wait(reason: str) -> bool:
        waits.append(reason)
        return len(waits) <= 3  # offline for the first three failures

    result = run_validation(
        Path("."), config, FakeSandbox(), install_runner=install, wait_for_network=wait
    )

    assert result.status.value == "passed"
    assert len(install.specs) == 4 and len(waits) == 3  # asked after each of the 3 failures
    assert waits[0] == "the 'install' check"
    assert len({s.run_id for s in install.specs}) == 4


def test_an_install_that_fails_while_online_is_not_waited_for() -> None:
    config = parse_validation_config(CONFIG)
    install = ScriptedInstall([failed()])

    result = run_validation(
        Path("."),
        config,
        FakeSandbox(),
        install_runner=install,
        wait_for_network=lambda reason: False,
    )

    assert result.checks[0].status.value == "failed"
    assert len(install.specs) == 1
