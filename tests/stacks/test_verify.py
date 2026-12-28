"""Verifying a stack in the sandbox: the image exists, its tools answer, the repository's
dependencies install and its commands run; and what failed is told apart from the repository's own
failing tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.agents.stack.detect import detect_stack
from gtaf_factory.orchestrator.stacks.verify import (
    COMMAND_FAILED,
    IMAGE_MISSING,
    NETWORK_REFUSED,
    READONLY_FS,
    TIMEOUT,
    TOOLCHAIN_MISSING,
    classify,
    verify_stack,
)
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.models import CheckResult, CheckStatus
from tests.stacks.test_proposal import go_bundle, go_toolchain
from tests.validation_engine.support import FakeSandbox, sandbox_result


class FakeDocker:
    def __init__(self, present: bool = True) -> None:
        self.present = present
        self.asked: list[str] = []

    def inspect_image(self, image: str):  # type: ignore[no-untyped-def]
        self.asked.append(image)
        return {"Id": "sha256:abc"} if self.present else None


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.23\n", encoding="utf-8")
    return tmp_path


def verify(repo: Path, main: FakeSandbox, *, install: FakeSandbox | None = None, docker=None):  # type: ignore[no-untyped-def]
    manifest = detect_stack(repo)
    return verify_stack(
        bundle=go_bundle(),
        toolchains=[go_toolchain(smoke=["go version"])],
        manifest=manifest,
        workspace=repo,
        docker=docker or FakeDocker(),
        runner=main,
        install_runner=install or FakeSandbox(),
    )


def ran(box: FakeSandbox) -> list[str]:
    return box.commands


def result(status: CheckStatus, **kw: object) -> CheckResult:
    return CheckResult(
        name="c",
        command="go test",
        required=False,
        timeout_seconds=60,
        status=status,
        **kw,  # type: ignore[arg-type]
    )


# ----- the classification ------------------------------------------------------------


@pytest.mark.parametrize(
    ("kw", "status", "expected"),
    [
        ({}, CheckStatus.PASSED, "ok"),
        ({}, CheckStatus.TIMED_OUT, TIMEOUT),
        ({"exit_code": 127}, CheckStatus.FAILED, TOOLCHAIN_MISSING),
        (
            {"exit_code": 1, "stderr": "bash: go: command not found"},
            CheckStatus.FAILED,
            TOOLCHAIN_MISSING,
        ),
        (
            {"exit_code": 1, "stderr": "mkdir /root/x: read-only file system"},
            CheckStatus.FAILED,
            READONLY_FS,
        ),
        (
            {"exit_code": 1, "stderr": "dial tcp: lookup proxy.golang.org: no such host"},
            CheckStatus.FAILED,
            NETWORK_REFUSED,
        ),
        ({"exit_code": 1, "stdout": "--- FAIL: TestSum"}, CheckStatus.FAILED, COMMAND_FAILED),
    ],
)
def test_a_failed_command_is_told_apart_by_what_it_says(
    kw: dict[str, object], status: CheckStatus, expected: str
) -> None:
    assert classify(result(status, **kw)) == expected


# ----- the steps ------------------------------------------------------------------------------


def test_a_missing_image_stops_before_anything_runs(repo: Path) -> None:
    main = FakeSandbox()

    outcome = verify(repo, main, docker=FakeDocker(present=False))

    assert not outcome.ok and outcome.fault == IMAGE_MISSING
    assert "bash sandbox/bundles/go/build_image.sh" in outcome.summary
    assert ran(main) == []


def test_a_working_stack_passes_every_step(repo: Path) -> None:
    main, install = FakeSandbox(), FakeSandbox()

    outcome = verify(repo, main, install=install)

    assert outcome.ok and outcome.fault is None and outcome.repository_failures == ()
    assert ran(main)[0] == "go version"  # the smoke check comes first
    assert ran(install) == ["go mod download"]  # the install goes through the install runner
    assert [s.network_mode for s in install.specs] == [NetworkMode.PROXY]
    assert all(s.network_mode is NetworkMode.NONE for s in main.specs)
    assert {s.image for s in main.specs + install.specs} == {"ai-factory-go:0.1.0"}
    assert outcome.summary.startswith("The stack works:")


def test_a_toolchain_that_does_not_answer_stops_at_the_smoke_check(repo: Path) -> None:
    main = FakeSandbox(
        {
            "go version": sandbox_result(
                SandboxStatus.FAILED, exit_code=127, stderr="sh: go: command not found"
            )
        }
    )
    install = FakeSandbox()

    outcome = verify(repo, main, install=install)

    assert not outcome.ok and outcome.fault == TOOLCHAIN_MISSING
    assert "does not answer in the image" in outcome.summary and "go version" in outcome.summary
    assert ran(install) == []  # nothing of the repository was touched


def test_an_install_that_cannot_reach_its_registry_is_a_stack_fault(repo: Path) -> None:
    install = FakeSandbox(
        {
            "go mod download": sandbox_result(
                SandboxStatus.FAILED,
                exit_code=1,
                stderr="dial tcp: lookup proxy.golang.org: no such host",
            )
        }
    )

    outcome = verify(repo, FakeSandbox(), install=install)

    assert not outcome.ok and outcome.fault == NETWORK_REFUSED
    assert "go mod download" in outcome.summary


def test_a_command_that_writes_to_the_read_only_root_is_a_stack_fault(repo: Path) -> None:
    main = FakeSandbox(
        {
            "go test ./...": sandbox_result(
                SandboxStatus.FAILED, exit_code=1, stderr="open /root/.cache: read-only file system"
            )
        }
    )

    outcome = verify(repo, main)

    assert not outcome.ok and outcome.fault == READONLY_FS


def test_a_command_that_times_out_is_a_stack_fault(repo: Path) -> None:
    main = FakeSandbox({"go test ./...": sandbox_result(SandboxStatus.TIMED_OUT, exit_code=None)})

    outcome = verify(repo, main)

    assert not outcome.ok and outcome.fault == TIMEOUT


def test_a_repository_whose_own_tests_fail_still_has_a_working_stack(repo: Path) -> None:
    main = FakeSandbox(
        {
            "go test ./...": sandbox_result(
                SandboxStatus.FAILED, exit_code=1, stdout="--- FAIL: TestSum"
            )
        }
    )

    outcome = verify(repo, main)

    assert outcome.ok and outcome.fault is None
    assert outcome.repository_failures == ("go test ./...",)
    assert "failed on their merits" in outcome.summary and "go test ./..." in outcome.summary


def test_the_result_is_plain_data_for_the_proposal_record(repo: Path) -> None:
    import json

    outcome = verify(repo, FakeSandbox())

    data = outcome.to_dict()
    assert data["ok"] is True and data["image"] == "ai-factory-go:0.1.0"
    assert {c["outcome"] for c in data["checks"]} == {"ok"}
    json.dumps(data)  # storable as the proposal's JSON column


# ----- found by a real run: /tmp is noexec --------------------------------------------------


def test_a_tool_that_cannot_run_what_it_built_is_a_stack_fault_not_a_failing_test(
    repo: Path,
) -> None:
    """Go built its test binary in /tmp (mounted noexec) and could not run it. Before the fix this
    counted as the repository's own failing test, and the stack was declared working."""
    from gtaf_factory.orchestrator.stacks.verify import EXEC_DENIED

    main = FakeSandbox(
        {
            "go test ./...": sandbox_result(
                SandboxStatus.FAILED,
                exit_code=1,
                stdout="fork/exec /tmp/go-build1/b001/app.test: permission denied FAIL",
            )
        }
    )

    outcome = verify(repo, main)

    assert not outcome.ok and outcome.fault == EXEC_DENIED
    assert "permission denied" in outcome.summary


def test_the_prompt_teaches_where_a_built_program_may_run() -> None:
    from gtaf_factory.prompts.stack.v1 import EXAMPLE_TOOLCHAIN, render_system_prompt

    prompt = render_system_prompt()
    assert "both mounted noexec" in prompt and "GOTMPDIR=/workspace" in prompt
    assert EXAMPLE_TOOLCHAIN["layer"]["env"]["GOTMPDIR"] == "/workspace"  # type: ignore[index]
