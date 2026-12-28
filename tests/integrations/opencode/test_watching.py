"""A person can watch the coding agent: the harness passes what it does to ``on_activity`` while the
runtime runs, and stops watching when the run is over, whatever the result."""

from __future__ import annotations

import json
from pathlib import Path

from gtaf_factory.agents.engineer.harness import AgentActivity
from gtaf_factory.agents.engineer.models import CodingStatus, CodingTask
from gtaf_factory.integrations.opencode import OpenCodeHarness
from gtaf_factory.integrations.opencode.process import ProcessOutcome
from gtaf_factory.integrations.opencode.runtime import Launch


def event(tool: str, **inputs: str) -> str:
    return json.dumps(
        {
            "type": "tool_use",
            "part": {"tool": tool, "state": {"status": "completed", "input": inputs}},
        }
    )


class WatchableRuntime:
    """What the sandbox runtime offers: a mount, and a place to send the lines as they arrive."""

    workspace_mount = "/workspace"

    def __init__(self, lines: list[str], write: str | None = None) -> None:
        self.lines = lines
        self.write = write
        self.observer = None
        self.observed_during_run = False

    def observe(self, on_line) -> None:  # type: ignore[no-untyped-def]
        self.observer = on_line

    def launch(self, task: CodingTask, workspace: Path) -> Launch:
        return Launch(argv=["opencode"], cwd=workspace, env_names=[], secrets=[], metadata={})

    def run(self, launch: Launch, task: CodingTask, workspace: Path) -> ProcessOutcome:
        self.observed_during_run = self.observer is not None
        for line in self.lines:
            if self.observer is not None:
                self.observer(line)
        if self.write:
            (workspace / self.write).write_text("x", encoding="utf-8")
        return ProcessOutcome(0, "\n".join(self.lines), "", False)


def test_the_agent_activity_reaches_the_observer_while_the_run_is_going(
    repo: Path, task_for
) -> None:
    runtime = WatchableRuntime(
        [event("read", filePath="/workspace/a.py"), event("edit", filePath="/workspace/a.py")],
        write="a.py",
    )
    harness = OpenCodeHarness(runtime=runtime)
    seen: list[AgentActivity] = []
    harness.on_activity = seen.append

    result = harness.run(task_for("write hello.txt"), repo)

    assert runtime.observed_during_run
    assert [(a.kind, a.text) for a in seen] == [("read", "a.py"), ("edit", "a.py")]
    assert result.status is CodingStatus.SUCCESS, result.failure_reason
    assert runtime.observer is None  # watching stopped with the run


def test_watching_stops_even_when_the_run_fails(repo: Path, task_for) -> None:
    class Crashing(WatchableRuntime):
        def run(self, launch, task, workspace):  # type: ignore[no-untyped-def]
            self.observed_during_run = self.observer is not None
            raise OSError("no docker")

    runtime = Crashing([])
    harness = OpenCodeHarness(runtime=runtime)
    harness.on_activity = lambda activity: None

    result = harness.run(task_for("noop"), repo)

    assert result.status is CodingStatus.FAILED
    assert runtime.observer is None


def test_without_an_observer_the_runtime_is_not_asked_to_watch(repo: Path, task_for) -> None:
    runtime = WatchableRuntime([event("read", filePath="a.py")])
    harness = OpenCodeHarness(runtime=runtime)

    harness.run(task_for("noop"), repo)

    assert not runtime.observed_during_run


def test_a_runtime_that_cannot_hand_over_output_is_simply_not_watched(repo: Path, task_for) -> None:
    harness = OpenCodeHarness()  # the host runtime collects its output, it does not stream it
    harness.on_activity = lambda activity: None

    result = harness.run(task_for("noop"), repo)

    assert result.status is not None  # it ran (and failed to find OpenCode), nothing else changed
