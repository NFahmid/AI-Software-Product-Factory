"""The engine says which check is about to run, so a person can see what CI is doing."""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.validation_engine import run_validation
from tests.validation_engine.support import FakeSandbox, make_config


def test_each_check_is_announced_before_it_runs_and_completed_after() -> None:
    events: list[str] = []
    sandbox = FakeSandbox()
    config = make_config("lint: ruff check .", "test: pytest -q")

    run_validation(
        Path("."),
        config,
        sandbox,
        on_check_start=lambda check: events.append(f"start {check.name}"),
        on_check_complete=lambda result: events.append(f"done {result.name}"),
    )

    assert events == ["start lint", "done lint", "start test", "done test"]


def test_checks_that_run_side_by_side_are_all_announced_first() -> None:
    events: list[str] = []
    config = make_config(
        "lint: ruff check . | , parallel: true", "test: pytest -q | , parallel: true"
    )

    run_validation(
        Path("."),
        config,
        FakeSandbox(),
        on_check_start=lambda check: events.append(f"start {check.name}"),
        on_check_complete=lambda result: events.append(f"done {result.name}"),
    )

    assert events[:2] == ["start lint", "start test"]
    assert sorted(events[2:]) == ["done lint", "done test"]


def test_a_skipped_check_is_not_announced_as_started() -> None:
    started: list[str] = []
    config = make_config(
        "install: pip install -r r.txt | , stop_on_failure: true", "test: pytest -q"
    )
    sandbox = FakeSandbox({"pip install -r r.txt": _failed()})

    run_validation(
        Path("."), config, sandbox, on_check_start=lambda check: started.append(check.name)
    )

    assert started == ["install"]  # `test` was skipped, never started


def _failed():  # type: ignore[no-untyped-def]
    from gtaf_factory.sandbox.models import SandboxStatus
    from tests.validation_engine.support import sandbox_result

    return sandbox_result(SandboxStatus.FAILED, exit_code=1)
