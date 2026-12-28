import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from gtaf_factory.agents.engineer.agent import EngineeringAgent
from gtaf_factory.agents.engineer.context import (
    AssembledContext,
    ContextTooLargeError,
    build_coding_task,
)
from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
)
from gtaf_factory.agents.engineer.testing import FakeCodingHarness
from tests.agents.engineer.context.conftest import budget, inputs, repository, review_source

ROOT = Path(__file__).resolve().parents[3]


def test_agent_passes_task_and_workspace_to_harness(task: CodingTask, tmp_path: Path) -> None:
    harness = FakeCodingHarness()
    result = EngineeringAgent(harness).implement(task, tmp_path)
    assert result.status is CodingStatus.SUCCESS
    assert harness.calls == [(task, tmp_path)]


def test_agent_returns_failure_outcomes_unchanged(task: CodingTask, tmp_path: Path) -> None:
    for status, category in [
        (CodingStatus.FAILED, FailureCategory.COMMAND_FAILURE),
        (CodingStatus.TIMEOUT, FailureCategory.TIMEOUT),
        (CodingStatus.NO_CHANGES, FailureCategory.NO_CHANGES),
    ]:
        harness = FakeCodingHarness(status, failure_category=category)
        result = EngineeringAgent(harness).implement(task, tmp_path)
        assert (result.status, result.failure_category) == (status, category)


class _BrokenHarness(CodingHarness):
    name = "broken"

    def run(self, task: CodingTask, workspace: Path) -> CodingResult:
        raise RuntimeError("secret-looking detail must not leak")


def test_agent_contains_a_harness_that_raises(task: CodingTask, tmp_path: Path) -> None:
    result = EngineeringAgent(_BrokenHarness()).implement(task, tmp_path)
    assert result.status is CodingStatus.FAILED
    assert result.failure_category is FailureCategory.UNKNOWN
    assert result.harness_name == "broken"
    assert "RuntimeError" in (result.failure_reason or "")
    assert "secret-looking" not in (result.failure_reason or "")


def test_agent_and_fake_do_not_import_opencode() -> None:
    """Checked in a fresh interpreter, since this process may already have imported it."""
    code = (
        "import sys\n"
        "import gtaf_factory.agents.engineer\n"
        "import gtaf_factory.agents.engineer.agent, gtaf_factory.agents.engineer.testing\n"
        "loaded = [m for m in sys.modules if m.startswith('gtaf_factory.integrations.opencode')]\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, cwd=ROOT)


def _assembled(iteration: int = 1) -> AssembledContext:
    return build_coding_task(
        inputs(iteration, [review_source(1)] if iteration > 1 else None),
        repository(),
        model="m",
        provider="p",
        timeout_seconds=30,
        budget=budget(),
    )


def test_run_assembles_the_task_then_runs_the_harness_on_it(tmp_path: Path) -> None:
    seen: list[tuple[uuid.UUID, int, Path]] = []

    def assembler(workflow_id: uuid.UUID, iteration: int, workspace: Path) -> AssembledContext:
        seen.append((workflow_id, iteration, workspace))
        return _assembled(iteration)

    harness = FakeCodingHarness()
    workflow_id = uuid.uuid4()
    run = EngineeringAgent(harness, assembler).run(workflow_id, 2, tmp_path)

    assert seen == [(workflow_id, 2, tmp_path)]
    assert harness.calls == [(run.context.task, tmp_path)]  # the assembled task, unchanged
    assert run.context.task.iteration == 2 and run.context.task.previous_review_feedback
    assert run.result.status is CodingStatus.SUCCESS


def test_run_propagates_assembly_errors_without_calling_the_harness(tmp_path: Path) -> None:
    def assembler(workflow_id: uuid.UUID, iteration: int, workspace: Path) -> AssembledContext:
        raise ContextTooLargeError("too big", sizes={"design": 9}, limits={"design": 1})

    harness = FakeCodingHarness()
    with pytest.raises(ContextTooLargeError):
        EngineeringAgent(harness, assembler).run(uuid.uuid4(), 1, tmp_path)
    assert harness.calls == []


def test_run_needs_an_assembler(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="assembler"):
        EngineeringAgent(FakeCodingHarness()).run(uuid.uuid4(), 1, tmp_path)
