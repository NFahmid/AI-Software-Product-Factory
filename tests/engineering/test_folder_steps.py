"""The engineering run follows the check list's folders.

A repository with a ``backend/`` and a ``frontend/`` has an install check and a test check per
part. The run installs each in its folder, and the baseline (and the tests after the agent) runs
every test check in its folder: the run is green only when all of them pass, and a failure says
which check, in which folder, failed.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtaf_factory.orchestrator.engineer.run import _run_tests, _setup, _test_failure_detail
from gtaf_factory.orchestrator.engineer.run_context import RunFailure
from gtaf_factory.orchestrator.engineer.run_models import CommandStep, RepositoryConfig
from gtaf_factory.sandbox.policies import NetworkMode
from tests.validation_engine.support import FakeSandbox, sandbox_result

IMAGE = "ai-factory-node-npm:0.2.0"
SETUP = [CommandStep(name="frontend-install", command=["npm", "ci"], working_directory="frontend")]
TESTS = [
    CommandStep(
        name="backend-test", command=["python", "-m", "pytest", "-q"], working_directory="backend"
    ),
    CommandStep(name="frontend-test", command=["npx", "jest"], working_directory="frontend"),
]


def make_ctx(repo: Path, runner: FakeSandbox, **repository: Any) -> Any:
    deps = SimpleNamespace(
        repository=RepositoryConfig(name="g/p", base_branch="main", **repository),
        install_runner=runner,
        runner=runner,
        sandbox_image=IMAGE,
    )
    return SimpleNamespace(
        deps=deps,
        wf="wf-1",
        run_id="eng-1",
        repo=repo,
        iteration=1,
        phase="clone",
        events=[],
        logs={},
        options=SimpleNamespace(max_log_chars=10_000),
        audit=lambda kind, name, **meta: None,
        commit_db=lambda: None,
        clean=lambda text: text,
        retrying=lambda step, fn, reset=None: fn(),
    )


def test_each_install_runs_in_its_folder_through_the_proxy(tmp_path: Path) -> None:
    runner = FakeSandbox()
    ctx = make_ctx(tmp_path, runner, setup_steps=SETUP)

    _setup(ctx)

    [spec] = runner.specs
    assert spec.command == ["npm", "ci"] and spec.workdir == "frontend"
    assert spec.network_mode is NetworkMode.PROXY


def test_every_test_check_runs_in_its_folder_and_all_must_pass(tmp_path: Path) -> None:
    runner = FakeSandbox()
    ctx = make_ctx(tmp_path, runner, test_steps=TESTS)

    summary = _run_tests(ctx, "baseline")

    assert [(s.command, s.workdir) for s in runner.specs] == [
        (["python", "-m", "pytest", "-q"], "backend"),
        (["npx", "jest"], "frontend"),
    ]
    assert all(s.network_mode is NetworkMode.NONE for s in runner.specs)
    assert summary.passed is True
    assert summary.commands == [
        "cd backend && python -m pytest -q",
        "cd frontend && npx jest",
    ]


def test_one_failing_part_fails_the_run_and_the_failure_names_its_check_and_folder(
    tmp_path: Path,
) -> None:
    runner = FakeSandbox(
        {"npx jest": sandbox_result(exit_code=1, stdout="Tests: 2 failed, 5 passed, 7 total")}
    )
    ctx = make_ctx(tmp_path, runner, test_steps=TESTS)

    summary = _run_tests(ctx, "baseline")

    assert summary.passed is False and summary.exit_code == 1
    assert summary.failed_check == "frontend-test" and summary.failed_directory == "frontend"
    detail = _test_failure_detail(ctx, summary)
    assert "`cd frontend && npx jest`" in detail
    assert "the 'frontend-test' check of the validation config" in detail


def test_a_missing_tool_says_which_image_lacks_it(tmp_path: Path) -> None:
    runner = FakeSandbox({"npx jest": sandbox_result(exit_code=127)})
    ctx = make_ctx(tmp_path, runner, test_steps=TESTS)

    detail = _test_failure_detail(ctx, _run_tests(ctx, "baseline"))

    assert f"`npx` is not in the sandbox image {IMAGE}" in detail
    assert "Node.js but no" not in detail  # the old, now wrong, advice


def test_without_test_checks_the_configured_command_runs_at_the_root(tmp_path: Path) -> None:
    runner = FakeSandbox()
    ctx = make_ctx(tmp_path, runner, test_command=["pytest", "-q"])

    summary = _run_tests(ctx, "post_run")

    [spec] = runner.specs
    assert spec.command == ["pytest", "-q"] and spec.workdir is None
    assert summary.passed is True and summary.commands == []


def test_a_failed_install_names_the_folder(tmp_path: Path) -> None:
    runner = FakeSandbox({"npm ci": sandbox_result(exit_code=1, stderr="ENOTFOUND")})
    ctx = make_ctx(tmp_path, runner, setup_steps=SETUP)

    with pytest.raises(RunFailure, match="cd frontend && npm ci"):
        _setup(ctx)
