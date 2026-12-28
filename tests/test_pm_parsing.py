"""Tests for ``gtaf_factory.orchestrator.pm.parsing.parse_pm_output``."""

import pytest

from gtaf_factory.orchestrator.pm.parsing import PMOutputParseError, parse_pm_output

_VALID = """{"opportunity": {"a": 1}, "user_story": {"b": 2}}"""


def test_parses_plain_json() -> None:
    result = parse_pm_output(_VALID)
    assert result.opportunity == {"a": 1}
    assert result.user_story == {"b": 2}


def test_strips_markdown_json_fence() -> None:
    fenced = f"```json\n{_VALID}\n```"
    result = parse_pm_output(fenced)
    assert result.opportunity == {"a": 1}


def test_strips_plain_markdown_fence() -> None:
    fenced = f"```\n{_VALID}\n```"
    result = parse_pm_output(fenced)
    assert result.user_story == {"b": 2}


def test_malformed_json_raises() -> None:
    with pytest.raises(PMOutputParseError):
        parse_pm_output("{not valid json")


def test_missing_top_level_key_raises() -> None:
    with pytest.raises(PMOutputParseError):
        parse_pm_output('{"opportunity": {}}')


def test_non_object_top_level_raises() -> None:
    with pytest.raises(PMOutputParseError):
        parse_pm_output("[1, 2, 3]")


def test_non_object_nested_value_raises() -> None:
    with pytest.raises(PMOutputParseError):
        parse_pm_output('{"opportunity": "not an object", "user_story": {}}')
