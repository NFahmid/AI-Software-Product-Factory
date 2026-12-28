"""The engineering run fetches a repository's dependencies before anything runs offline.

``flutter pub get`` is the only step with a network (the install proxy); the baseline, the coding
agent and CI read the packages from ``.pub-cache`` in the workspace. These tests drive ``_setup`` on
its own and check the junk that step and the Flutter tools leave behind.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtaf_factory.agents.engineer.failures import classify
from gtaf_factory.database.models.audit_event import AuditEventType
from gtaf_factory.engineering.workspace_digest import (
    changed_paths,
    digest_workspace,
    is_junk,
    stack_excludes,
    write_local_excludes,
)
from gtaf_factory.orchestrator.engineer.run import _setup
from gtaf_factory.orchestrator.engineer.run_context import RunFailure
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings, RepositoryConfig
from gtaf_factory.policy_engine.invariants import ENGINEERING_RETRY_STEPS
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode
from tests.validation_engine.support import FakeSandbox, sandbox_result

IMAGE = "ai-factory-flutter:0.2.0"


def make_ctx(
    repo: Path, *, setup: list[list[str]], install: FakeSandbox | None, main: FakeSandbox
) -> Any:
    repository = RepositoryConfig(
        name="g/p", base_branch="main", sandbox_image=IMAGE, setup_commands=setup
    )
    deps = SimpleNamespace(
        repository=repository, install_runner=install, runner=main, sandbox_image=IMAGE
    )
    events: list[tuple[str, dict[str, Any]]] = []
    ctx = SimpleNamespace(
        deps=deps,
        wf="wf-1",
        run_id="eng-1",
        repo=repo,
        iteration=1,
        phase="clone",
        events=events,
        audit=lambda kind, name, **meta: events.append((name, meta)),
        commit_db=lambda: None,
        clean=lambda text: text,
        retrying=lambda step, fn, reset=None: fn(),
    )
    return ctx


def test_the_install_runs_on_the_install_runner_with_the_proxy(tmp_path: Path) -> None:
    install, main = FakeSandbox(), FakeSandbox()
    ctx = make_ctx(tmp_path, setup=[["flutter", "pub", "get"]], install=install, main=main)

    _setup(ctx)

    assert install.commands == ["flutter pub get"] and main.commands == []
    [spec] = install.specs
    assert spec.network_mode is NetworkMode.PROXY and spec.image == IMAGE
    assert spec.git_read_only is True
    assert [name for name, _ in ctx.events] == ["setup_done"]
    assert ctx.phase == "setup"


def test_without_an_install_runner_the_main_runner_is_used(tmp_path: Path) -> None:
    main = FakeSandbox()
    ctx = make_ctx(tmp_path, setup=[["flutter", "pub", "get"]], install=None, main=main)

    _setup(ctx)

    assert main.commands == ["flutter pub get"]


def test_a_repository_without_install_checks_skips_the_step(tmp_path: Path) -> None:
    install = FakeSandbox()
    ctx = make_ctx(tmp_path, setup=[], install=install, main=FakeSandbox())

    _setup(ctx)

    assert install.specs == []
    assert [name for name, _ in ctx.events] == ["setup_skipped"]
    assert ctx.phase == "clone"  # nothing was done, so the phase did not move


def test_a_failed_install_stops_the_run_and_says_why_and_what_to_check(tmp_path: Path) -> None:
    install = FakeSandbox(
        {
            "flutter pub get": sandbox_result(
                SandboxStatus.FAILED,
                exit_code=69,
                stderr="Could not resolve host: pub.dev\nfailed",
            )
        }
    )
    ctx = make_ctx(tmp_path, setup=[["flutter", "pub", "get"]], install=install, main=FakeSandbox())

    with pytest.raises(RunFailure) as failure:
        _setup(ctx)

    message = str(failure.value)
    assert failure.value.phase == "setup"
    assert failure.value.category == "VALIDATION_FAILED"
    assert "SETUP_FAILING" in message and "`flutter pub get`" in message
    assert "exit code 69" in message and "Could not resolve host: pub.dev" in message
    assert "PREVIEW_EGRESS_ALLOWLIST" in message
    assert [name for name, _ in ctx.events] == ["setup_failed"]


def test_a_timed_out_install_is_a_failure_too(tmp_path: Path) -> None:
    install = FakeSandbox(
        {"flutter pub get": sandbox_result(status=SandboxStatus.TIMED_OUT, exit_code=None)}
    )
    ctx = make_ctx(tmp_path, setup=[["flutter", "pub", "get"]], install=install, main=FakeSandbox())

    with pytest.raises(RunFailure, match="TIMED_OUT"):
        _setup(ctx)


def test_the_failure_is_classified_as_a_setup_problem_to_fix_in_the_config() -> None:
    failure = RunFailure("VALIDATION_FAILED", "setup", "SETUP_FAILING: installing failed")

    info = classify(failure, "setup", scrub=lambda t: t)

    assert info.category.value == "COMMAND_FAILURE"
    assert info.reason.value == "SETUP_FAILING"
    assert info.recommended_action.value == "FIX_CONFIG"


def test_setup_is_a_step_the_retry_policy_knows() -> None:
    assert "setup" in ENGINEERING_RETRY_STEPS


# ----- junk a Flutter project leaves in the workspace ------------------------------------------


def write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def test_the_fetched_packages_and_tool_folders_are_never_part_of_a_change() -> None:
    assert is_junk(".pub-cache/hosted/pub.dev/path-1.9.1/lib/path.dart")
    assert is_junk(".dart_tool/package_config.json")
    assert not is_junk("lib/main.dart")


def test_build_is_junk_only_in_a_dart_project(tmp_path: Path) -> None:
    flutter, other = tmp_path / "flutter", tmp_path / "web"
    write(flutter, {"pubspec.yaml": "name: a", "lib/a.dart": "x", "build/unit_test_assets/x": "1"})
    write(other, {"package.json": "{}", "src/a.js": "x", "build/real_source.js": "1"})

    assert "build/unit_test_assets/x" not in digest_workspace(flutter)
    assert "lib/a.dart" in digest_workspace(flutter)
    assert "build/real_source.js" in digest_workspace(other)  # not a Dart project: it is source


def test_running_the_tests_in_a_flutter_workspace_is_not_a_change(tmp_path: Path) -> None:
    write(tmp_path, {"pubspec.yaml": "name: a", "lib/a.dart": "x"})
    before = digest_workspace(tmp_path)

    write(
        tmp_path,
        {
            "build/unit_test_assets/AssetManifest.bin": "x",
            ".dart_tool/package_config.json": "{}",
            ".pub-cache/hosted/pub.dev/p/lib/p.dart": "y",
            ".flutter-plugins-dependencies": "{}",
        },
    )

    assert changed_paths(before, digest_workspace(tmp_path)) == frozenset()


def test_the_exclude_file_hides_them_from_git_in_a_dart_project_only(tmp_path: Path) -> None:
    flutter, other = tmp_path / "flutter", tmp_path / "web"
    write(flutter, {"pubspec.yaml": "name: a"})
    write(other, {"package.json": "{}"})

    assert "/build/" in stack_excludes(flutter) and ".pub-cache/" in stack_excludes(flutter)
    assert "/build/" not in stack_excludes(other) and ".pub-cache/" in stack_excludes(other)

    (flutter / ".git" / "info").mkdir(parents=True)
    added = write_local_excludes(flutter, stack_excludes(flutter))
    assert ".dart_tool/" in added
    assert "/build/" in (flutter / ".git" / "info" / "exclude").read_text("utf-8")


# ----- settings and policy ----------------------------------------------------------------------


def test_the_flutter_image_is_a_setting_and_the_sandbox_may_start_it() -> None:
    from gtaf_factory.sandbox.policies import SandboxPolicy

    assert EngineeringSettings().flutter_sandbox_image.startswith("ai-factory-flutter:")
    assert "ai-factory-flutter:" in SandboxPolicy().image_allowed_prefixes


def test_the_validation_policy_lets_the_flutter_tools_run() -> None:
    from gtaf_factory.policy_engine import PolicyEngine

    engine = PolicyEngine.from_directory()

    for command in (["flutter", "pub", "get"], ["flutter", "test", "--no-pub"], ["dart", "test"]):
        assert engine.evaluate_command(command, context="validation").allowed, command
    assert not engine.evaluate_command(["flutter", "pub", "get"], context="harness").allowed
    assert AuditEventType.TOOL_INVOCATION  # the audit kind the step records under
