"""run_validation against a mocked sandbox: ordering, statuses, stop-on-failure, spec shape."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.sandbox.errors import (
    SandboxError,
    SandboxFailureCategory,
    docker_failure,
    policy_violation,
)
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine import (
    CheckKind,
    CheckStatus,
    CiFailureCategory,
    RunStatus,
    run_validation,
)
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return tmp_path


def statuses(result) -> list[str]:
    return [c.status.value for c in result.checks]


# ----- outcomes ---------------------------------------------------------------------------


def test_all_checks_pass(workspace):
    sandbox = FakeSandbox({"npm run lint": sandbox_result(stdout="lint ok\n")})
    config = make_config("install: npm install", "lint: npm run lint", "test: npm test")
    result = run_validation(workspace, config, sandbox)

    assert result.status is RunStatus.PASSED and result.passed
    assert statuses(result) == ["passed"] * 3
    assert [c.name for c in result.checks] == ["install", "lint", "test"]
    assert sandbox.commands == ["npm install", "npm run lint", "npm test"]  # in order
    lint = result.checks[1]
    assert (lint.exit_code, lint.stdout, lint.command) == (0, "lint ok\n", "npm run lint")
    assert lint.started_at is not None and lint.ended_at is not None
    assert lint.duration_seconds == 1.5
    assert result.started_at <= result.ended_at and result.duration_seconds >= 0
    assert result.required_failures == []


def test_a_failing_check_is_reported_with_exit_code_and_output(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=2, stdout="o", stderr="3 errors")
    sandbox = FakeSandbox({"npm run lint": failed})
    result = run_validation(workspace, make_config("lint: npm run lint", "test: npm test"), sandbox)

    assert result.status is RunStatus.FAILED and not result.passed
    lint, test = result.checks
    assert (lint.status, lint.exit_code, lint.stderr) == (CheckStatus.FAILED, 2, "3 errors")
    assert test.status is CheckStatus.PASSED  # without stop_on_failure the rest still runs
    assert result.required_failures == ["lint"]


def test_a_timeout_is_reported_as_timed_out(workspace):
    timed_out = sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137)
    sandbox = FakeSandbox({"npm test": timed_out})
    result = run_validation(
        workspace, make_config("test: npm test | , timeout_seconds: 7"), sandbox
    )

    check = result.checks[0]
    assert check.status is CheckStatus.TIMED_OUT and check.exit_code == 137
    assert check.failure_category is CiFailureCategory.TIMEOUT
    assert "within 7s" in (check.failure_reason or "")
    assert result.status is RunStatus.FAILED
    assert sandbox.specs[0].timeout_seconds == 7  # the configured timeout reaches the sandbox


@pytest.mark.parametrize(
    "sandbox_status", [SandboxStatus.OOM_KILLED, SandboxStatus.DISK_LIMIT_EXCEEDED]
)
def test_resource_kills_are_failures_with_a_reason(workspace, sandbox_status):
    sandbox = FakeSandbox({"npm test": sandbox_result(sandbox_status, exit_code=137)})
    result = run_validation(workspace, make_config("test: npm test"), sandbox)
    assert result.checks[0].status is CheckStatus.FAILED
    assert result.checks[0].failure_category is CiFailureCategory.RESOURCE_LIMIT
    assert "killed" in (result.checks[0].failure_reason or "")


def test_a_command_the_policy_refuses_is_rejected_not_run(workspace):
    refusal = policy_violation("executable 'curl' is denied", rule_id="command.denied_executable")
    sandbox = FakeSandbox({"curl http://evil.example": refusal})
    result = run_validation(
        workspace,
        make_config("fetch: curl http://evil.example", "lint: npm run lint"),
        sandbox,
    )

    fetch = result.checks[0]
    assert fetch.status is CheckStatus.REJECTED and fetch.exit_code is None
    assert "command.denied_executable" in (fetch.failure_reason or "")
    assert fetch.stdout == "" and fetch.stderr == ""
    assert result.status is RunStatus.FAILED and result.required_failures == ["fetch"]
    assert statuses(result) == ["rejected", "passed"]


def test_an_infrastructure_failure_is_an_error_and_ends_the_run(workspace):
    down = docker_failure("docker is not running")
    sandbox = FakeSandbox({"npm install": down})
    result = run_validation(
        workspace, make_config("install: npm install", "lint: npm run lint"), sandbox
    )

    assert statuses(result) == ["error", "skipped"]
    assert result.status is RunStatus.ERROR  # distinct from FAILED: the code was never judged
    assert "DOCKER_FAILURE" in (result.checks[0].failure_reason or "")
    assert sandbox.commands == ["npm install"]  # nothing else was attempted


def test_infrastructure_error_is_never_reported_as_a_policy_rejection(workspace):
    error = SandboxError(SandboxFailureCategory.IMAGE_NOT_FOUND, "sandbox image is not available")
    result = run_validation(workspace, make_config("t: npm test"), FakeSandbox({"npm test": error}))
    assert result.checks[0].status is CheckStatus.ERROR


# ----- stop_on_failure --------------------------------------------------------------------


def test_stop_on_failure_skips_the_remaining_checks(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
    sandbox = FakeSandbox({"npm install": failed})
    config = make_config(
        "install: npm install | , stop_on_failure: true", "lint: npm run lint", "test: npm test"
    )
    result = run_validation(workspace, config, sandbox)

    assert statuses(result) == ["failed", "skipped", "skipped"]
    assert sandbox.commands == ["npm install"]  # the skipped checks never reached the sandbox
    skipped = result.checks[1]
    assert skipped.started_at is None and skipped.exit_code is None
    reason = skipped.failure_reason or ""
    assert "install" in reason and "stop_on_failure" in reason
    assert skipped.failure_category is None
    assert result.status is RunStatus.FAILED
    assert result.required_failures == ["install", "lint", "test"]


def test_config_wide_stop_on_failure_and_per_check_override(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
    sandbox = FakeSandbox({"npm run lint": failed})
    config = make_config(
        "lint: npm run lint | , stop_on_failure: false",
        "test: npm test | , stop_on_failure: true",
        "build: npm run build",
        default_stop=True,
    )
    result = run_validation(workspace, config, sandbox)
    assert statuses(result) == ["failed", "passed", "passed"]  # lint opted out of stopping

    sandbox = FakeSandbox({"npm test": failed})
    result = run_validation(workspace, config, sandbox)
    assert statuses(result) == ["passed", "failed", "skipped"]


def test_without_stop_on_failure_every_check_runs(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
    sandbox = FakeSandbox({"npm install": failed, "npm test": failed})
    result = run_validation(
        workspace,
        make_config("install: npm install", "lint: npm run lint", "test: npm test"),
        sandbox,
    )
    assert statuses(result) == ["failed", "passed", "failed"]
    assert len(sandbox.specs) == 3


@pytest.mark.parametrize(
    "outcome",
    [
        sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137),
        policy_violation("denied", rule_id="command.not_allowed"),
    ],
)
def test_a_timeout_or_rejection_also_triggers_stop_on_failure(workspace, outcome):
    sandbox = FakeSandbox({"npm install": outcome})
    config = make_config("install: npm install | , stop_on_failure: true", "lint: npm run lint")
    assert statuses(run_validation(workspace, config, sandbox))[1] == "skipped"


def test_a_failing_optional_check_neither_stops_nor_fails_the_run(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
    sandbox = FakeSandbox({"npm run lint": failed})
    config = make_config(
        "lint: npm run lint | , required: false", "test: npm test", default_stop=True
    )
    result = run_validation(workspace, config, sandbox)

    assert statuses(result) == ["failed", "passed"]
    assert result.status is RunStatus.PASSED and result.required_failures == []


# ----- what the sandbox is asked to do ----------------------------------------------------


def test_every_check_goes_through_the_validation_context_with_a_locked_down_spec(workspace):
    sandbox = FakeSandbox()
    config = make_config("lint: npm run lint | , working_directory: packages/web", "test: npm test")
    run_validation(workspace, config, sandbox, workflow_id="wf-9", run_id="run-9")

    assert sandbox.contexts == ["validation", "validation"]
    first, second = sandbox.specs
    assert first.command == ["npm", "run", "lint"]  # an argv list: no shell anywhere
    assert (first.workdir, second.workdir) == ("packages/web", None)
    assert (first.workflow_id, first.run_id, second.run_id) == ("wf-9", "run-9-1", "run-9-2")
    assert first.workspace_path == workspace
    assert first.network_mode is NetworkMode.NONE and first.git_read_only is True
    assert first.command_validator is None  # the policy's own command check applies
    assert first.image is None and first.timeout_seconds == 300


def test_caller_can_choose_the_image_and_network_but_the_config_cannot(workspace):
    sandbox = FakeSandbox()
    run_validation(
        workspace,
        make_config("install: npm ci"),
        sandbox,
        image="ai-factory-sandbox:node",
        network_mode=NetworkMode.PROXY,
    )
    assert sandbox.specs[0].image == "ai-factory-sandbox:node"
    assert sandbox.specs[0].network_mode is NetworkMode.PROXY


def test_workspace_may_be_a_string_path(workspace):
    sandbox = FakeSandbox()
    run_validation(str(workspace), make_config("t: npm test"), sandbox)
    assert sandbox.specs[0].workspace_path == workspace


def test_generated_run_ids_are_valid_and_distinct(workspace):
    sandbox = FakeSandbox()
    run_validation(workspace, make_config("a: npm test", "b: npm run lint"), sandbox)
    ids = [s.run_id for s in sandbox.specs]
    assert len(set(ids)) == 2 and all(i.startswith("val-") for i in ids)


# ----- output -----------------------------------------------------------------------------


def test_captured_output_is_redacted(workspace):
    default_redactor.register("hunter2-super-secret")
    try:
        leaky = sandbox_result(
            stdout="token=hunter2-super-secret\n", stderr="glpat" + "-abcdefghij123456"
        )
        result = run_validation(
            workspace, make_config("t: npm test"), FakeSandbox({"npm test": leaky})
        )
    finally:
        default_redactor.clear()
    check = result.checks[0]
    assert (
        "hunter2-super-secret" not in check.stdout
        and "glpat" + "-abcdefghij123456" not in check.stderr
    )


def test_the_result_is_a_plain_serialisable_object(workspace):
    result = run_validation(workspace, make_config("t: npm test"), FakeSandbox())
    dumped = result.model_dump(mode="json")
    assert dumped["status"] == "passed" and dumped["checks"][0]["status"] == "passed"


# ----- failure categories -----------------------------------------------------------------


def test_a_failed_check_gets_its_category_from_its_kind(workspace):
    for name, extra, kind, category in [
        ("install", "", CheckKind.INSTALL, CiFailureCategory.INSTALL_FAILURE),
        ("lint", "", CheckKind.LINT, CiFailureCategory.LINT_FAILURE),
        ("test", "", CheckKind.TEST, CiFailureCategory.TEST_FAILURE),
        ("Tests", "", CheckKind.TEST, CiFailureCategory.TEST_FAILURE),
        ("build", "", CheckKind.BUILD, CiFailureCategory.BUILD_FAILURE),
        ("typecheck", "", CheckKind.OTHER, CiFailureCategory.COMMAND_FAILURE),
        ("static", "| , kind: lint", CheckKind.LINT, CiFailureCategory.LINT_FAILURE),
        ("lint", "| , kind: other", CheckKind.OTHER, CiFailureCategory.COMMAND_FAILURE),
    ]:
        failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
        sandbox = FakeSandbox({"npm run x": failed})
        result = run_validation(workspace, make_config(f"{name}: npm run x {extra}"), sandbox)

        check = result.checks[0]
        assert (check.kind, check.status, check.failure_category) == (
            kind,
            CheckStatus.FAILED,
            category,
        )
        assert check.failure_reason == f"'{name}' failed with exit code 1"


def test_passed_and_skipped_checks_have_no_category(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
    sandbox = FakeSandbox({"npm install": failed})
    config = make_config("install: npm install | , stop_on_failure: true", "lint: npm run lint")
    install, lint = run_validation(workspace, config, sandbox).checks
    assert install.failure_category is CiFailureCategory.INSTALL_FAILURE
    assert (lint.status, lint.failure_category) == (CheckStatus.SKIPPED, None)

    ok = run_validation(workspace, make_config("lint: npm run lint"), FakeSandbox()).checks[0]
    assert (ok.failure_category, ok.failure_reason) == (None, None)


def test_a_sandbox_error_is_a_docker_failure(workspace):
    result = run_validation(
        workspace,
        make_config("t: npm test"),
        FakeSandbox({"npm test": docker_failure("daemon is not running")}),
    )
    check = result.checks[0]
    assert check.failure_category is CiFailureCategory.DOCKER_FAILURE
    assert "daemon is not running" in (check.failure_reason or "")


# ----- progress callback ------------------------------------------------------------------


def test_on_check_complete_sees_every_check_in_order_including_skipped(workspace):
    failed = sandbox_result(SandboxStatus.FAILED, exit_code=1)
    sandbox = FakeSandbox({"npm install": failed})
    seen: list[tuple[str, str]] = []
    config = make_config("install: npm install | , stop_on_failure: true", "lint: npm run lint")
    run_validation(
        workspace,
        config,
        sandbox,
        on_check_complete=lambda r: seen.append((r.name, r.status.value)),
    )
    assert seen == [("install", "failed"), ("lint", "skipped")]
