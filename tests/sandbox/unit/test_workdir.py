"""``SandboxSpec.workdir``: run a command in a sub-directory of the workspace."""

from __future__ import annotations

import pytest

from gtaf_factory.sandbox.command_builder import assert_safe_create_args
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.sandbox.mounts import validate_workdir
from tests.sandbox.unit.conftest import Scenario, make_spec
from tests.sandbox.unit.test_policy_and_builder import build
from tests.sandbox.unit.test_runner import expect, runner_for


def _workdir_arg(args: list[str]) -> str:
    return args[args.index("--workdir") + 1]


def test_default_workdir_is_the_workspace_root(workspace, policy):
    assert _workdir_arg(build(workspace, policy).args) == "/workspace"


def test_workdir_is_a_posix_path_under_the_mount(workspace, policy):
    plan = build(workspace, policy, workdir="packages/web")
    assert _workdir_arg(plan.args) == "/workspace/packages/web"


def test_spec_rejects_unsafe_workdir(workspace):
    for workdir in [
        "",
        "/etc",
        "../x",
        "a/../b",
        "a//b",
        "a/./b",
        ".git",
        "a\b",
        "a b",
        "a;b",
        "$HOME",
        "x" * 300,
    ]:
        with pytest.raises(SandboxError) as exc:
            make_spec(workspace, workdir=workdir)
        assert exc.value.category is SandboxFailureCategory.INVALID_INPUT


def test_builder_backstop_rejects_a_workdir_outside_the_mount(workspace, policy):
    args = build(workspace, policy).args
    args[args.index("--workdir") + 1] = "/workspace/../etc"
    with pytest.raises(SandboxError) as exc:
        assert_safe_create_args(args, policy, workspace.parent)
    assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION
    args[args.index("--workdir") + 1] = "/etc"
    with pytest.raises(SandboxError):
        assert_safe_create_args(args, policy, workspace.parent)


def test_validate_workdir_accepts_an_existing_directory(workspace):
    (workspace / "packages" / "web").mkdir(parents=True)
    validate_workdir(workspace, "packages/web")
    validate_workdir(workspace, None)


def test_validate_workdir_rejects_a_missing_or_non_directory(workspace):
    (workspace / "file.txt").write_text("x")
    for workdir in ("missing", "file.txt", "missing/deeper"):
        with pytest.raises(SandboxError) as exc:
            validate_workdir(workspace, workdir)
        assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION


def test_validate_workdir_rejects_a_symlink(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (workspace / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks here")
    with pytest.raises(SandboxError) as exc:
        validate_workdir(workspace, "link")
    assert exc.value.category is SandboxFailureCategory.POLICY_VIOLATION


def test_runner_creates_the_container_in_the_workdir(workspace, policy, clock, sink):
    (workspace / "app").mkdir()
    runner, cli = runner_for(policy, Scenario(exit_after=1), clock, sink)
    runner.run(make_spec(workspace, workdir="app"))
    create = next(args for op, args in cli.calls if op == "create")
    assert _workdir_arg(create) == "/workspace/app"


def test_runner_refuses_a_missing_workdir_before_creating_a_container(
    workspace, policy, clock, sink
):
    runner, cli = runner_for(policy, Scenario(exit_after=1), clock, sink)
    expect(
        SandboxFailureCategory.POLICY_VIOLATION,
        runner.run,
        make_spec(workspace, workdir="nope"),
    )
    assert "create" not in cli.ops()
