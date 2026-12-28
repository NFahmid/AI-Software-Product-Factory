"""OpenCode's event lines become "what is it doing now" activity, as they arrive."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from gtaf_factory.agents.engineer.harness import AgentActivity
from gtaf_factory.integrations.opencode.live import LiveEvents


def feed(*events: Any, prefixes: tuple[str, ...] = ("/workspace/",)) -> list[AgentActivity]:
    seen: list[AgentActivity] = []
    live = LiveEvents(seen.append, strip_prefixes=prefixes)
    for event in events:
        live.feed(event if isinstance(event, str) else json.dumps(event))
    return seen


def tool(
    name: str, args: dict[str, Any], status: str = "completed", **state: Any
) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "part": {"tool": name, "state": {"status": status, "input": args, **state}},
    }


def test_an_edit_names_the_file_without_the_mount_and_counts_the_lines() -> None:
    (found,) = feed(
        tool(
            "edit",
            {
                "filePath": "/workspace/frontend/src/Nav.tsx",
                "oldString": "a\nb",
                "newString": "a\nb\nc\nd",
            },
        )
    )

    assert found == AgentActivity("edit", "frontend/src/Nav.tsx", "+4 -2")


def test_a_write_says_how_many_lines_were_written() -> None:
    (found,) = feed(tool("write", {"filePath": "/workspace/app/new.py", "content": "x\ny\nz\n"}))

    assert found == AgentActivity("write", "app/new.py", "3 lines")


def test_a_read_and_a_search_are_shown_quietly() -> None:
    read, search = feed(
        tool("read", {"filePath": "/workspace/README.md"}),
        tool("grep", {"pattern": "def main", "path": "/workspace/backend"}),
    )

    assert read == AgentActivity("read", "README.md", None)
    assert search.kind == "search" and "grep def main in backend" in search.text


def test_a_command_shows_its_first_words_how_long_it_took_and_a_failing_exit() -> None:
    ok, bad = feed(
        tool("bash", {"command": "npm test\n  -- --ci"}, time={"start": 0, "end": 14_000}),
        tool("bash", {"command": "pytest -q"}, metadata={"exit": 1}),
    )

    assert ok == AgentActivity("run", "npm test -- --ci", "14s")
    assert bad == AgentActivity("run", "pytest -q", "exit 1")


def test_a_refused_tool_call_is_marked_failed_with_the_reason() -> None:
    (found,) = feed(
        tool(
            "bash",
            {"command": "curl http://x"},
            status="error",
            error="The user rejected permission to use this specific tool call.",
        )
    )

    assert found.kind == "run" and found.detail is not None
    assert found.detail.startswith("failed: The user rejected permission")


def test_the_plan_the_agent_keeps_is_summed_up() -> None:
    (found,) = feed(
        tool(
            "todowrite",
            {
                "todos": [
                    {"content": "add the field", "status": "completed"},
                    {"content": "wire the form", "status": "in_progress"},
                    {"content": "write tests", "status": "pending"},
                ]
            },
        )
    )

    assert found == AgentActivity("note", "plan: 1 of 3 done · now: wire the form")


def test_what_the_model_says_is_a_one_line_note() -> None:
    (found,) = feed({"type": "text", "part": {"text": "  Now wiring the\n form into the page. "}})

    assert found == AgentActivity("note", "Now wiring the form into the page.")


def test_usage_adds_up_over_the_model_steps() -> None:
    def step(tokens_in: int, tokens_out: int, cost: float) -> dict[str, Any]:
        return {
            "type": "step_finish",
            "part": {"tokens": {"input": tokens_in, "output": tokens_out}, "cost": cost},
        }

    first, second = feed(step(1000, 100, 0.01), step(2000, 300, 0.02))

    assert first.kind == "usage" and first.text.startswith("1 model step ·")
    assert second.text == "2 model steps · 3,000 tokens in · 400 out"
    assert second.detail == "$0.0300"


def test_an_error_event_is_reported_with_its_message() -> None:
    (found,) = feed({"type": "error", "error": {"name": "APIError", "data": {"message": "boom"}}})

    assert found == AgentActivity("note", "error: boom")


def test_the_host_workspace_path_is_stripped_too(tmp_path: Path) -> None:
    here = tmp_path.as_posix() + "/"
    (found,) = feed(tool("read", {"filePath": here + "src/a.py"}), prefixes=(here,))

    assert found.text == "src/a.py"


def test_lines_that_are_not_events_are_ignored() -> None:
    assert feed("", "not json", "[1, 2]", '{"no": "type"}', {"type": "step_start"}) == []


def test_an_observer_that_raises_cannot_break_the_feed() -> None:
    calls: list[str] = []

    def explode(activity: AgentActivity) -> None:
        calls.append(activity.text)
        raise RuntimeError("the screen is gone")

    live = LiveEvents(explode)
    live.feed(json.dumps(tool("read", {"filePath": "a.py"})))
    live.feed(json.dumps(tool("read", {"filePath": "b.py"})))

    assert calls == ["a.py", "b.py"]
