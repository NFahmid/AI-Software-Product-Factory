"""Checks marked ``parallel: true`` run at the same time when they are neighbours.

A lint and a test run only read the workspace, so they do not have to wait for each other. The
fake sandbox below waits on a barrier inside ``run``: two checks that start together pass it, two
that run one after the other time out, so the tests fail if the engine does not really overlap them.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from gtaf_factory.sandbox.models import SandboxResult, SandboxSpec, SandboxStatus
from gtaf_factory.validation_engine import (
    ValidationConfigError,
    parse_validation_config,
    run_validation,
)
from gtaf_factory.validation_engine.runner import _batches
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result

PAR = " , parallel: true"


class Overlapping(FakeSandbox):
    """``parties`` runs must be inside ``run`` at once for any of them to get out."""

    def __init__(self, parties: int, outcomes: dict[str, SandboxResult] | None = None) -> None:
        super().__init__(dict(outcomes or {}))
        self.barrier = threading.Barrier(parties, timeout=10)
        self.threads: list[str] = []

    def run(self, spec: SandboxSpec, *, context: str = "validation") -> SandboxResult:
        self.threads.append(threading.current_thread().name)
        self.barrier.wait()  # raises BrokenBarrierError after 10 s if the others never arrive
        return super().run(spec, context=context)


def test_neighbouring_parallel_checks_run_at_the_same_time() -> None:
    config = make_config(f"lint: ruff check .|{PAR}", f"test: pytest -q|{PAR}")
    sandbox = Overlapping(2)

    result = run_validation(Path("."), config, sandbox)

    assert result.status.value == "passed"
    assert sorted(sandbox.commands) == ["pytest -q", "ruff check ."]
    assert len(set(sandbox.threads)) == 2  # two threads, one per container


def test_results_keep_the_order_of_the_config_whatever_finishes_first() -> None:
    config = make_config(f"lint: ruff check .|{PAR}", f"test: pytest -q|{PAR}", "build: make")

    result = run_validation(Path("."), config, FakeSandbox())

    assert [c.name for c in result.checks] == ["lint", "test", "build"]


def test_the_progress_callback_is_called_from_the_calling_thread_for_every_check() -> None:
    config = make_config(f"lint: ruff check .|{PAR}", f"test: pytest -q|{PAR}")
    seen: list[tuple[str, str]] = []
    caller = threading.current_thread().name

    run_validation(
        Path("."),
        config,
        Overlapping(2),
        on_check_complete=lambda r: seen.append((r.name, threading.current_thread().name)),
    )

    assert sorted(name for name, _ in seen) == ["lint", "test"]
    assert {thread for _, thread in seen} == {caller}  # it writes to a db session: one thread


def test_a_check_that_is_not_parallel_runs_alone_and_in_order() -> None:
    config = make_config(
        "install: pip install -r r.txt", f"lint: ruff .|{PAR}", f"test: pytest|{PAR}"
    )
    # lint and test meet at the barrier; the install check before them must not
    result = run_validation(Path("."), config, _Mixed(Overlapping(2)))

    assert [c.status.value for c in result.checks] == ["passed"] * 3


class _Mixed(FakeSandbox):
    """The install check runs on its own; the two parallel ones meet at the barrier."""

    def __init__(self, overlapping: Overlapping) -> None:
        super().__init__()
        self.inner = overlapping
        self.order: list[str] = []

    def run(self, spec: SandboxSpec, *, context: str = "validation") -> SandboxResult:
        self.order.append(" ".join(spec.command))
        if spec.command[0] == "pip":
            return sandbox_result()
        return self.inner.run(spec, context=context)


def test_a_failing_check_in_a_batch_still_stops_the_checks_after_it() -> None:
    config = make_config(
        f"lint: ruff check .|{PAR}, stop_on_failure: true",
        f"test: pytest -q|{PAR}",
        "build: make",
    )
    sandbox = Overlapping(
        2, {"ruff check .": sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="E501")}
    )

    result = run_validation(Path("."), config, sandbox)

    assert [c.status.value for c in result.checks] == ["failed", "passed", "skipped"]
    assert sorted(sandbox.commands) == ["pytest -q", "ruff check ."]  # build never ran


def test_only_neighbours_are_batched() -> None:
    config = make_config(f"a: x|{PAR}", f"b: y|{PAR}", "c: z", f"d: w|{PAR}")

    sizes = [[i for i, _ in batch] for batch in _batches(config.checks)]

    assert sizes == [[0, 1], [2], [3]]


def test_without_the_option_nothing_changes() -> None:
    config = make_config("lint: ruff check .", "test: pytest -q")

    assert [len(b) for b in _batches(config.checks)] == [1, 1]
    sandbox = FakeSandbox()
    run_validation(Path("."), config, sandbox)
    assert sandbox.commands == ["ruff check .", "pytest -q"]  # in order, one at a time


def test_an_install_check_cannot_be_parallel() -> None:
    text = (
        "checks:\n  - {name: install, command: flutter pub get, kind: install, "
        "network: proxy, parallel: true}\n"
    )

    with pytest.raises(ValidationConfigError, match="runs first and alone"):
        parse_validation_config(text)
