"""OpenCode's JSON events turned into "what is it doing now", one line at a time.

``opencode run --format json`` writes one event per line. The sandbox runner can hand those lines
over as they arrive (``SandboxSpec.on_output``); ``LiveEvents`` reads each one and tells an observer
what happened in words that do not name the tool (``gtaf_factory.agents.engineer.harness.AgentActivity``).

OpenCode reports a tool call when it *finishes*, so there is no "now editing" event: the newest
activity is the last thing that completed, and the quiet time since it is the model thinking.
The event shapes are not a documented contract (see ``events.py``), so every accessor tolerates
missing keys and a line that is not an event is ignored. Observation only: nothing here can change
the run, and an observer that raises is ignored.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from gtaf_factory.agents.engineer.harness import ActivityObserver, AgentActivity

MAX_TEXT_CHARS = 120
MAX_NOTE_CHARS = 160

_EDIT_TOOLS = frozenset({"edit", "multiedit", "patch", "apply_patch", "applypatch"})
_SEARCH_TOOLS = frozenset({"grep", "glob", "list", "ls", "find", "webfetch", "websearch"})


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _lines(value: object) -> int:
    """How many lines a piece of text has (an empty string has none)."""
    text = value if isinstance(value, str) else ""
    return len(text.splitlines()) if text else 0


def _one_line(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _seconds(state: Mapping[str, Any]) -> float | None:
    took = _mapping(state.get("time"))
    start, end = took.get("start"), took.get("end")
    if isinstance(start, int | float) and isinstance(end, int | float) and end >= start:
        return (end - start) / 1000
    return None


def _took(seconds: float | None) -> str | None:
    if seconds is None or seconds < 1:
        return None
    return (
        f"{int(round(seconds))}s"
        if seconds < 60
        else f"{int(seconds // 60)}m {int(seconds % 60):02d}s"
    )


class LiveEvents:
    """Feed it stdout line by line; it calls ``emit`` for each thing worth showing."""

    def __init__(self, emit: ActivityObserver, *, strip_prefixes: Sequence[str] = ()) -> None:
        self._emit = emit
        self._prefixes = tuple(p for p in strip_prefixes if p)
        self._steps = 0
        self._input = 0
        self._output = 0
        self._cost = 0.0

    # ----- input ------------------------------------------------------------------------------

    def feed(self, line: str) -> None:
        text = line.strip()
        if not text.startswith("{"):
            return
        try:
            event = json.loads(text)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        try:
            for activity in self._activities(event):
                self._emit(activity)
        except Exception:  # noqa: BLE001 - an observer must never break the run it watches
            return

    # ----- events -----------------------------------------------------------------------------

    def _activities(self, event: Mapping[str, Any]) -> list[AgentActivity]:
        kind = event.get("type")
        part = _mapping(event.get("part"))
        if kind == "tool_use":
            found = self._tool(part)
            return [found] if found else []
        if kind == "text":
            message = _one_line(str(part.get("text") or ""), MAX_NOTE_CHARS)
            return [AgentActivity("note", message)] if message else []
        if kind in ("step_finish", "step-finish"):
            return self._usage(part)
        if kind == "error":
            error = _mapping(event.get("error"))
            data = _mapping(error.get("data"))
            message = str(data.get("message") or error.get("message") or error.get("name") or "")
            return [AgentActivity("note", "error: " + _one_line(message, MAX_NOTE_CHARS))]
        return []

    def _usage(self, part: Mapping[str, Any]) -> list[AgentActivity]:
        tokens = _mapping(part.get("tokens"))
        self._steps += 1
        for key, attr in (("input", "_input"), ("output", "_output")):
            value = tokens.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(self, attr, getattr(self, attr) + value)
        cost = part.get("cost")
        if isinstance(cost, int | float) and not isinstance(cost, bool):
            self._cost += float(cost)
        text = (
            f"{self._steps} model step{'s' if self._steps != 1 else ''} · "
            f"{self._input:,} tokens in · {self._output:,} out"
        )
        return [AgentActivity("usage", text, f"${self._cost:.4f}" if self._cost else None)]

    def _path(self, value: object) -> str:
        text = str(value or "").strip()
        for prefix in self._prefixes:
            if text.startswith(prefix):
                text = text[len(prefix) :]
                break
        if text.startswith("./"):
            text = text[2:]
        return text if len(text) <= MAX_TEXT_CHARS else "…" + text[-(MAX_TEXT_CHARS - 1) :]

    def _tool(self, part: Mapping[str, Any]) -> AgentActivity | None:
        tool = str(part.get("tool") or "").lower()
        if not tool:
            return None
        state = _mapping(part.get("state"))
        args = _mapping(state.get("input"))
        failed = state.get("status") == "error"
        problem = _one_line(str(state.get("error") or ""), 90) if failed else ""

        if tool in _EDIT_TOOLS:
            target = self._path(args.get("filePath") or args.get("path") or args.get("file"))
            if not target:
                target = _one_line(str(args.get("patchText") or "patch"), MAX_TEXT_CHARS)
            added, removed = _lines(args.get("newString")), _lines(args.get("oldString"))
            detail = f"+{added} -{removed}" if added or removed else None
            return AgentActivity("edit", target, f"failed: {problem}" if failed else detail)
        if tool == "write":
            target = self._path(args.get("filePath") or args.get("path"))
            count = _lines(args.get("content"))
            detail = f"{count} line{'s' if count != 1 else ''}" if count else None
            return AgentActivity(
                "write", target or "a file", f"failed: {problem}" if failed else detail
            )
        if tool == "read":
            target = self._path(args.get("filePath") or args.get("path"))
            return AgentActivity(
                "read", target or "a file", f"failed: {problem}" if failed else None
            )
        if tool == "bash":
            command = _one_line(str(args.get("command") or ""), MAX_TEXT_CHARS)
            detail = _took(_seconds(state))
            exit_code = _mapping(state.get("metadata")).get("exit")
            if failed:
                detail = f"failed: {problem}" if problem else "failed"
            elif isinstance(exit_code, int) and exit_code != 0:
                detail = f"exit {exit_code}" + (f" · {detail}" if detail else "")
            return AgentActivity("run", command or "a command", detail)
        if tool in _SEARCH_TOOLS:
            query = args.get("pattern") or args.get("query") or args.get("url") or args.get("path")
            where = self._path(args.get("path")) if args.get("pattern") else ""
            text = f"{tool} {_one_line(str(query or ''), 80)}".strip()
            if where:
                text += f" in {where}"
            return AgentActivity("search", text, f"failed: {problem}" if failed else None)
        if tool in ("todowrite", "todo"):
            return self._plan(args)
        return AgentActivity("note", f"used {tool}", f"failed: {problem}" if failed else None)

    @staticmethod
    def _plan(args: Mapping[str, Any]) -> AgentActivity | None:
        todos = [t for t in (args.get("todos") or []) if isinstance(t, dict)]
        if not todos:
            return None
        done = sum(1 for t in todos if t.get("status") == "completed")
        current = next((t for t in todos if t.get("status") == "in_progress"), None)
        text = f"plan: {done} of {len(todos)} done"
        if current is not None:
            text += " · now: " + _one_line(str(current.get("content") or ""), 90)
        return AgentActivity("note", text)
