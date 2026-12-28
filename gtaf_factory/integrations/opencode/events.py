"""Parsing of ``opencode run --format json`` output (one JSON event per line).

Event shapes observed with OpenCode 1.18.x (not a documented contract, so every
accessor is tolerant of missing keys):

* ``{"type": "step_finish", "part": {"tokens": {"input", "output", "reasoning",
  "cache": {"read", "write"}}, "cost": 0, ...}}`` once per model step;
* ``{"type": "tool_use", "part": {"tool": "write", "state": {"status": ...}}}``;
* ``{"type": "error", "error": {"name", "data": {"message", "statusCode", ...}}}``.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, TypeGuard

Event = dict[str, Any]


@dataclass(frozen=True, slots=True)
class ParsedOutput:
    events: list[Event]
    unparsed_lines: int


@dataclass(frozen=True, slots=True)
class Usage:
    """Token and cost totals; every field is ``None`` when OpenCode reported none."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_usd: float | None = None
    # Not part of CodingResult; kept for raw_metadata (reasoning/cache are reported apart).
    extra: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ErrorEvent:
    name: str
    message: str
    status_code: int | None
    is_retryable: bool | None


def parse_events(stdout: str) -> ParsedOutput:
    """Split ``stdout`` into JSON event objects, counting the lines that are not events."""
    events: list[Event] = []
    unparsed = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            unparsed += 1
            continue
        if isinstance(value, dict) and isinstance(value.get("type"), str):
            events.append(value)
        else:
            unparsed += 1
    return ParsedOutput(events, unparsed)


def usage_from_events(events: list[Event]) -> Usage:
    """Sum the per-step token counts and cost of all ``step_finish`` events."""
    steps = [
        e["part"]
        for e in events
        if e.get("type") in ("step_finish", "step-finish") and isinstance(e.get("part"), dict)
    ]
    token_dicts = [s["tokens"] for s in steps if isinstance(s.get("tokens"), dict)]
    costs = [s["cost"] for s in steps if _is_number(s.get("cost"))]
    if not token_dicts and not costs:
        return Usage()

    sums: Counter[str] = Counter()
    for tokens in token_dicts:
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        for key, value in (
            ("input", tokens.get("input")),
            ("output", tokens.get("output")),
            ("reasoning_tokens", tokens.get("reasoning")),
            ("cache_read_tokens", cache.get("read")),
            ("cache_write_tokens", cache.get("write")),
        ):
            if _is_int(value):
                sums[key] += value
    return Usage(
        input_tokens=sums["input"] if token_dicts else None,
        output_tokens=sums["output"] if token_dicts else None,
        estimated_cost_usd=float(sum(costs)) if costs else None,
        extra={k: v for k, v in sums.items() if k not in ("input", "output")},
    )


def parse_usage(stdout: str) -> Usage:
    """Token/cost usage from raw OpenCode JSON output; all ``None`` if it has none.

    ``input_tokens`` excludes cache reads/writes and ``output_tokens`` excludes
    reasoning tokens; both are available in ``Usage.extra``. ``estimated_cost_usd`` is
    whatever OpenCode reports, which is 0 for providers that expose no pricing.
    """
    return usage_from_events(parse_events(stdout).events)


def find_error(events: list[Event]) -> ErrorEvent | None:
    """The first ``error`` event, if any."""
    for event in events:
        if event.get("type") != "error":
            continue
        error = event.get("error")
        error = error if isinstance(error, dict) else {}
        data = error.get("data")
        data = data if isinstance(data, dict) else {}
        status = data.get("statusCode")
        retryable = data.get("isRetryable")
        return ErrorEvent(
            name=str(error.get("name") or "UnknownError"),
            message=str(data.get("message") or error.get("message") or ""),
            status_code=status if _is_int(status) else None,
            is_retryable=retryable if isinstance(retryable, bool) else None,
        )
    return None


_REJECTED = re.compile(r"rejected permission|prevents you from using this specific tool call", re.I)


def permission_refusals(events: list[Event]) -> list[str]:
    """One short description per tool call OpenCode refused on a permission rule.

    A refusal on an ask-rule ends a headless session; one on a deny-rule is handed back to the
    agent. Either way the person reading a failed run needs to know what was asked, e.g.
    ``bash: mkdir -p /tmp/nt && ...``.
    """
    found = []
    for event in events:
        part = event.get("part")
        if event.get("type") != "tool_use" or not isinstance(part, dict):
            continue
        state = part.get("state")
        if not isinstance(state, dict) or state.get("status") != "error":
            continue
        if not _REJECTED.search(str(state.get("error") or "")):
            continue
        inputs = state.get("input")
        inputs = inputs if isinstance(inputs, dict) else {}
        asked = inputs.get("command") or inputs.get("filePath") or inputs.get("path") or ""
        asked = " ".join(str(asked).split())
        found.append(f"{part.get('tool')}: {asked[:120]}" if asked else str(part.get("tool")))
    return found


def last_message(events: list[Event]) -> str:
    """The agent's last non-empty text message, on one line ("" if it said nothing).

    When a run ends with no changes this is usually why: the model declined the task or
    explained what it could not do.
    """
    for event in reversed(events):
        part = event.get("part")
        if event.get("type") != "text" or not isinstance(part, dict):
            continue
        text = " ".join(str(part.get("text") or "").split())
        if text:
            return text
    return ""


def summarize(events: list[Event]) -> dict[str, Any]:
    """Small, secret-free digest of the event stream for ``raw_metadata``."""
    types = Counter(str(e.get("type")) for e in events)
    tools = Counter(
        str(part.get("tool"))
        for e in events
        if e.get("type") == "tool_use" and isinstance(part := e.get("part"), dict)
    )
    session = next((e["sessionID"] for e in events if isinstance(e.get("sessionID"), str)), None)
    return {"event_types": dict(types), "tools": dict(tools), "session_id": session}


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return _is_int(value) or isinstance(value, float)
