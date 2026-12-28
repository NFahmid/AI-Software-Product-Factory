"""``CODING_EXECUTOR``: the container is the default and is never silently replaced."""

from __future__ import annotations

from typing import Any

import pytest

from gtaf_factory.agents.engineer.factory import UnsupportedCodingExecutorError, get_harness
from gtaf_factory.database.config import Settings
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.harness import HostRuntime
from gtaf_factory.integrations.opencode.runtime import SandboxRuntime


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


class FakeRunner:
    policy = None


def test_docker_is_the_default_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODING_EXECUTOR", raising=False)
    assert _settings().coding_executor == "docker"


def test_docker_without_a_runner_is_refused_instead_of_falling_back_to_the_host() -> None:
    with pytest.raises(UnsupportedCodingExecutorError, match="needs a sandbox runner"):
        get_harness(_settings(coding_harness="opencode"))


def test_docker_executor_builds_a_sandbox_runtime() -> None:
    harness = get_harness(
        _settings(coding_harness="opencode", openrouter_api_key="sk-or-v1-0123456789abcdef0123"),
        runner=FakeRunner(),
        sandbox_image="ai-factory-sandbox:0.2.0",
    )
    assert isinstance(harness, OpenCodeHarness)
    assert isinstance(harness._runtime, SandboxRuntime)  # noqa: SLF001


def test_host_executor_is_available_for_debugging() -> None:
    harness = get_harness(_settings(coding_harness="opencode", coding_executor="host"))
    assert isinstance(harness._runtime, HostRuntime)  # type: ignore[attr-defined]  # noqa: SLF001


def test_unknown_executor_is_a_clear_error() -> None:
    with pytest.raises(UnsupportedCodingExecutorError, match="docker, host"):
        get_harness(_settings(coding_harness="opencode", coding_executor="kubernetes"))
