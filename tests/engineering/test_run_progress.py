"""An engineering run says what it is doing, step by step, to whoever watches it.

The run clones, installs, tests, prepares the task, hands it to the coding agent, tests again,
commits and pushes. Each of those is a step with a result, so the screen shows more than "working".
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.orchestrator.engineer.run import _test_outcome, run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from tests.engineering.run_support import RunEnv, ScriptedHarness, make_run_env
from tests.review_loop.support import fixed_files


class Recorder(ProgressSink):
    def __init__(self) -> None:
        self.started: list[tuple[str, str]] = []
        self.finished: list[tuple[str, str | None, bool]] = []

    def step_started(self, stage: str, text: str) -> None:
        self.started.append((stage, text))

    def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
        self.finished.append((stage, result, ok))


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db, harness=ScriptedHarness(fixed_files))


def test_every_part_of_a_run_is_a_step_that_ends_with_a_result(env: RunEnv) -> None:
    recorder = Recorder()
    env.deps.progress = recorder

    result = run_engineering(env.workflow_id, 1, deps=env.deps, options=EngineeringRunOptions())

    assert result.succeeded, result.error_message
    texts = [text for _, text in recorder.started]
    assert all(stage == "engineering" for stage, _ in recorder.started)
    wanted = [
        "Cloning the repository",
        "Baseline tests",
        "Preparing what the coding agent will read",
        "The coding agent (",
        "Tests after the change",
        "Committing the change",
        "Pushing the branch",
    ]
    positions = [next(i for i, t in enumerate(texts) if t.startswith(w)) for w in wanted]
    assert positions == sorted(positions), texts  # in the order the run does them
    assert len(recorder.finished) == len(recorder.started)  # none left open
    assert all(ok for _, _, ok in recorder.finished)
    agent = next(
        r
        for t, (_, r, _) in zip(texts, recorder.finished, strict=True)
        if t.startswith("The coding agent (")
    )
    assert agent is not None and "file" in agent


def test_a_run_nobody_watches_behaves_the_same(env: RunEnv) -> None:
    assert env.deps.progress is None

    result = run_engineering(env.workflow_id, 1, deps=env.deps, options=EngineeringRunOptions())

    assert result.succeeded, result.error_message


def test_a_sink_that_raises_cannot_fail_the_run(env: RunEnv) -> None:
    class Broken(ProgressSink):
        def step_started(self, stage: str, text: str) -> None:
            raise RuntimeError("the screen is gone")

        def step_finished(self, stage: str, result: str | None = None, *, ok: bool = True) -> None:
            raise RuntimeError("the screen is gone")

    env.deps.progress = Broken()

    result = run_engineering(env.workflow_id, 1, deps=env.deps, options=EngineeringRunOptions())

    assert result.succeeded, result.error_message


@pytest.mark.parametrize(
    ("ok", "passed", "failed", "errors", "code", "expected"),
    [
        (True, 12, None, None, 0, "12 passed"),
        (False, 12, 3, None, 1, "3 failed, 12 passed"),
        (False, None, 2, 1, 1, "2 failed, 1 errors"),
        (True, None, None, None, 0, "passed"),
        (False, None, None, None, 2, "failed (exit code 2)"),
    ],
)
def test_a_test_run_is_put_in_words(ok, passed, failed, errors, code, expected) -> None:  # type: ignore[no-untyped-def]
    assert _test_outcome(ok, passed, failed, errors, code) == expected
