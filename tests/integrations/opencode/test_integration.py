"""Real OpenCode runs (network + model spend). Skipped unless explicitly enabled.

Enable with ``OPENCODE_IT_MODEL=<provider>/<model>`` (a small, cheap model), with
credentials available to OpenCode (``OPENROUTER_API_KEY`` for OpenRouter, or a login
stored by ``opencode providers login``). See docs/CODEBASE_GUIDE.md, the OpenCode adapter.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from gtaf_factory.agents.engineer.models import CodingStatus, CodingTask, FailureCategory
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.executable import (
    ExecutableNotFoundError,
    resolve_executable,
)
from tests.integrations.opencode.conftest import init_repo

pytestmark = [pytest.mark.integration, pytest.mark.opencode]

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _skip_reason() -> str | None:
    model = os.environ.get("OPENCODE_IT_MODEL", "")
    if "/" not in model:
        return (
            "set OPENCODE_IT_MODEL=<provider>/<model> (a small, cheap model) to run the "
            "real-OpenCode tests"
        )
    try:
        executable = resolve_executable()
    except ExecutableNotFoundError as exc:
        return f"opencode is not installed: {exc}"
    provider = model.split("/", 1)[0]
    if os.environ.get(f"{provider.upper()}_API_KEY"):
        return None
    try:
        listing = subprocess.run(
            [executable, "providers", "list"],
            capture_output=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        listing = ""
    if provider.lower() not in _ANSI.sub("", listing).lower():
        return (
            f"no credentials for provider '{provider}': set {provider.upper()}_API_KEY or run "
            "`opencode providers login`"
        )
    return None


_REASON = _skip_reason()
if _REASON:
    pytestmark.append(pytest.mark.skip(reason=_REASON))


@pytest.fixture
def real_task() -> Callable[..., CodingTask]:
    provider, _, model = os.environ["OPENCODE_IT_MODEL"].partition("/")

    def build(instructions: str, **overrides: object) -> CodingTask:
        fields: dict[str, object] = {
            "task_id": "it-1",
            "workflow_id": "it-wf",
            "story_id": "US-001",
            "design_id": "DES-001",
            "instructions": instructions,
            "design_spec_ref": "n/a",
            "provider": provider,
            "model": model,
            "timeout_seconds": 240,
        }
        fields.update(overrides)
        return CodingTask(**fields)  # type: ignore[arg-type]

    return build


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return init_repo(tmp_path / "workspace")


def test_creates_a_file(real_task: Callable[..., CodingTask], repo: Path) -> None:
    task = real_task("Create a file hello.txt containing the text hello. Do nothing else.")
    result = OpenCodeHarness().run(task, repo)

    assert result.status is CodingStatus.SUCCESS, (result.failure_reason, result.stdout[-1500:])
    assert "hello.txt" in result.changed_files
    assert "hello" in (repo / "hello.txt").read_text().lower()
    assert result.started_at < result.ended_at
    assert result.duration_seconds > 0
    assert (result.model, result.provider) == (task.model, task.provider)
    assert result.harness_name == "opencode"
    assert result.exit_code == 0


def test_short_timeout_is_a_timeout(real_task: Callable[..., CodingTask], repo: Path) -> None:
    task = real_task("Write a long essay about the history of computing.", timeout_seconds=1)
    result = OpenCodeHarness().run(task, repo)
    assert result.status is CodingStatus.TIMEOUT
    assert result.failure_category is FailureCategory.TIMEOUT
    assert result.duration_seconds < 30


def test_noop_task_is_no_changes(real_task: Callable[..., CodingTask], repo: Path) -> None:
    task = real_task("Reply with the single word OK. Do not create, edit or delete any file.")
    result = OpenCodeHarness().run(task, repo)
    assert result.status is CodingStatus.NO_CHANGES, (result.failure_reason, result.stdout[-1500:])
    assert result.changed_files == []


def test_invalid_model_is_a_clean_failure(real_task: Callable[..., CodingTask], repo: Path) -> None:
    task = real_task("say hi", model="no-such-model-xyz", timeout_seconds=120)
    result = OpenCodeHarness().run(task, repo)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.MODEL_FAILURE
    assert result.failure_reason
    assert "Traceback" not in result.failure_reason
    assert "\n    at " not in result.failure_reason  # no JS stack trace either
