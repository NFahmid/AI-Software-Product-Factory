"""A Dart / Flutter repository: its image, its install check (the only step with a network) and how
the other commands are told to read the packages that step fetched."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine import (
    ValidationConfigError,
    parse_validation_config,
    run_validation,
)
from gtaf_factory.validation_engine.stacks import FLUTTER_IMAGE, adapt_command, dart_stack
from tests.validation_engine.support import FakeSandbox, sandbox_result

FLUTTER_CONFIG = """
image: ai-factory-flutter:0.2.0
checks:
  - {name: install, command: flutter pub get, kind: install, network: proxy}
  - {name: analyze, command: flutter analyze --no-pub, kind: lint}
  - {name: test, command: flutter test --no-pub}
"""


# ----- the stack --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("commands", "tool"),
    [
        (["flutter test"], "flutter"),
        (["pytest", "flutter analyze"], "flutter"),
        (["dart test"], "dart"),
        (["fvm flutter test"], "flutter"),
        (["flutter.bat test"], "flutter"),
        (["pytest -q", "echo hi"], None),
        (["pytest -q", "npm test"], "npm"),  # npm is its own toolchain with its own image
        ([], None),
    ],
)
def test_the_stack_is_found_from_the_commands(commands: list[str], tool: str | None) -> None:
    stack = dart_stack(commands)

    assert (stack.tool if stack else None) == tool


def test_the_install_enforces_a_committed_lock_so_it_can_never_rewrite_it() -> None:
    stack = dart_stack(["flutter test"])
    assert stack is not None

    assert stack.install_command(lockfile=True) == "flutter pub get --enforce-lockfile"
    assert stack.install_command(lockfile=False) == "flutter pub get"
    check = stack.install_check(lockfile=True)
    assert check["network"] == "proxy" and check["kind"] == "install" and check["required"] is True


@pytest.mark.parametrize(
    ("written", "adapted"),
    [
        ("flutter test", "flutter test --no-pub"),
        ("flutter analyze --no-fatal-infos", "flutter analyze --no-pub --no-fatal-infos"),
        ("flutter test --no-pub", "flutter test --no-pub"),  # already there
        ("fvm flutter test", "flutter test --no-pub"),  # the image has the SDK, not fvm
        ("dart test", "dart test"),  # only flutter's commands take --no-pub
        ("pytest -q", "pytest -q"),
    ],
)
def test_commands_read_the_fetched_packages_instead_of_fetching(written: str, adapted: str) -> None:
    assert adapt_command(written) == adapted


def test_the_default_flutter_image_is_the_one_the_dockerfile_builds() -> None:
    assert FLUTTER_IMAGE == "ai-factory-flutter:0.2.0"
    assert "ai-factory-flutter" in Path(
        "gtaf_factory/sandbox/bundles/dart-flutter/build_image.sh"
    ).read_text("utf-8")


# ----- the config -------------------------------------------------------------------------------


def test_a_config_may_name_its_image_and_an_install_check_may_use_the_proxy() -> None:
    config = parse_validation_config(FLUTTER_CONFIG)

    assert config.image == "ai-factory-flutter:0.2.0"
    assert [c.network for c in config.checks] == ["proxy", "none", "none"]


@pytest.mark.parametrize("image", ["no-tag", "Bad Image:1", "ai-factory-flutter:", "x:y z", ""])
def test_an_image_must_be_a_name_and_a_tag(image: str) -> None:
    with pytest.raises(ValidationConfigError):
        parse_validation_config(f"image: '{image}'\nchecks:\n  - {{name: t, command: pytest}}\n")


def test_only_an_install_or_build_check_may_have_a_network() -> None:
    text = "checks:\n  - {name: lint, command: ruff check ., network: proxy}\n"

    with pytest.raises(ValidationConfigError, match="only for an install or build check"):
        parse_validation_config(text)


def test_a_build_check_may_use_the_install_proxy() -> None:
    text = "checks:\n  - {name: build, command: npm run build, kind: build, network: proxy}\n"

    assert parse_validation_config(text).checks[0].network == "proxy"


def test_the_network_is_off_unless_the_config_says_otherwise() -> None:
    config = parse_validation_config("checks:\n  - {name: t, command: pytest}\n")

    assert config.checks[0].network == "none" and config.image is None


# ----- the runner -------------------------------------------------------------------------------


def test_an_install_check_runs_on_the_install_runner_with_the_proxy_and_nothing_else_does() -> None:
    config = parse_validation_config(FLUTTER_CONFIG)
    main, install = FakeSandbox(), FakeSandbox()

    result = run_validation(
        Path("."), config, main, image="ai-factory-flutter:0.2.0", install_runner=install
    )

    assert result.status.value == "passed"
    assert install.commands == ["flutter pub get"]
    assert [s.network_mode for s in install.specs] == [NetworkMode.PROXY]
    assert main.commands == ["flutter analyze --no-pub", "flutter test --no-pub"]
    assert all(s.network_mode is NetworkMode.NONE for s in main.specs)
    assert {s.image for s in main.specs + install.specs} == {"ai-factory-flutter:0.2.0"}


def test_without_an_install_runner_the_install_uses_the_main_one_in_proxy_mode() -> None:
    config = parse_validation_config(FLUTTER_CONFIG)
    only = FakeSandbox()

    run_validation(Path("."), config, only)

    assert [s.network_mode for s in only.specs] == [
        NetworkMode.PROXY,
        NetworkMode.NONE,
        NetworkMode.NONE,
    ]


def test_a_failed_install_stops_nothing_by_itself_but_is_reported_as_the_install_check() -> None:
    config = parse_validation_config(FLUTTER_CONFIG)
    install = FakeSandbox(
        {"flutter pub get": sandbox_result(SandboxStatus.FAILED, exit_code=1, stderr="no host")}
    )

    result = run_validation(Path("."), config, FakeSandbox(), install_runner=install)

    install_result = result.checks[0]
    assert install_result.name == "install" and install_result.status.value == "failed"
    assert install_result.failure_category is not None
    assert install_result.failure_category.value == "INSTALL_FAILURE"
