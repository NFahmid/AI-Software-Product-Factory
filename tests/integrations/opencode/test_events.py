from __future__ import annotations

import json

from gtaf_factory.integrations.opencode.events import (
    find_error,
    parse_events,
    parse_usage,
    summarize,
)


def _line(**event: object) -> str:
    return json.dumps(event)


STEP = _line(
    type="step_finish",
    part={
        "tokens": {"total": 99, "input": 60, "output": 10, "reasoning": 4, "cache": {"read": 25}},
        "cost": 0.002,
    },
)


def test_parse_usage_sums_all_steps() -> None:
    stdout = "\n".join([_line(type="step_start"), STEP, STEP])
    usage = parse_usage(stdout)
    assert usage.input_tokens == 120
    assert usage.output_tokens == 20
    assert usage.estimated_cost_usd == 0.004
    assert usage.extra == {"reasoning_tokens": 8, "cache_read_tokens": 50}


def test_parse_usage_reports_zero_cost_as_given() -> None:
    event = _line(type="step_finish", part={"tokens": {"input": 5, "output": 1}, "cost": 0})
    usage = parse_usage(event)
    assert (usage.input_tokens, usage.output_tokens, usage.estimated_cost_usd) == (5, 1, 0.0)


def test_parse_usage_without_usage_info_is_all_none() -> None:
    for stdout in ("", "plain text\n", _line(type="step_start"), _line(type="error")):
        usage = parse_usage(stdout)
        assert (usage.input_tokens, usage.output_tokens, usage.estimated_cost_usd) == (
            None,
            None,
            None,
        )


def test_parse_usage_tolerates_odd_shapes() -> None:
    odd = "\n".join(
        [
            _line(type="step_finish", part={"tokens": "lots", "cost": "free"}),
            _line(type="step_finish", part="nope"),
            _line(type="step_finish", part={"tokens": {"input": True, "output": None}}),
        ]
    )
    usage = parse_usage(odd)
    assert usage.estimated_cost_usd is None
    assert usage.input_tokens == 0  # a token dict was present but held no usable counts


def test_parse_events_counts_unparsed_lines() -> None:
    parsed = parse_events(f'{_line(type="a")}\nnot json\n\n[1, 2]\n{{"no_type": 1}}\n')
    assert [e["type"] for e in parsed.events] == ["a"]
    assert parsed.unparsed_lines == 3


def test_find_error_extracts_fields() -> None:
    error = find_error(
        parse_events(
            _line(
                type="error",
                error={
                    "name": "APIError",
                    "data": {"message": "quota", "statusCode": 402, "isRetryable": False},
                },
            )
        ).events
    )
    assert error is not None
    assert (error.name, error.message, error.status_code, error.is_retryable) == (
        "APIError",
        "quota",
        402,
        False,
    )


def test_find_error_tolerates_missing_fields_and_absence() -> None:
    assert find_error(parse_events(_line(type="step_start")).events) is None
    error = find_error(parse_events(_line(type="error")).events)
    assert error is not None and error.name == "UnknownError" and error.message == ""


def test_summarize_is_a_small_digest() -> None:
    events = parse_events(
        "\n".join(
            [
                _line(type="step_start", sessionID="ses_1"),
                _line(type="tool_use", part={"tool": "write"}),
                _line(type="tool_use", part={"tool": "write"}),
                _line(type="tool_use", part={"tool": "bash"}),
            ]
        )
    ).events
    digest = summarize(events)
    assert digest["session_id"] == "ses_1"
    assert digest["tools"] == {"write": 2, "bash": 1}
    assert digest["event_types"] == {"step_start": 1, "tool_use": 3}


def test_last_message_is_the_last_non_empty_text_on_one_line() -> None:
    from gtaf_factory.integrations.opencode.events import last_message

    events = [
        {"type": "text", "part": {"type": "text", "text": "first"}},
        {"type": "text", "part": {"type": "text", "text": "I won't\n  do this"}},
        {"type": "tool_use", "part": {"type": "tool", "tool": "read"}},
        {"type": "text", "part": {"type": "text", "text": "  "}},
    ]
    assert last_message(events) == "I won't do this"
    assert last_message([]) == ""
