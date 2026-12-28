"""Reading a model's JSON reply: repair the slips models make, never change valid JSON."""

from __future__ import annotations

import json

import pytest

from gtaf_factory.factory_common.json_repair import (
    extract_object,
    parse_model_json,
    repair,
    strip_fence,
)


def test_valid_json_is_returned_as_it_is_and_not_marked_repaired() -> None:
    text = '{"a": "He said \\"hi\\", then left", "b": [1, 2, {"c": null}], "d": "x,y}z"}'
    value, repaired = parse_model_json(text)
    assert value == json.loads(text)
    assert repaired is False


def test_a_markdown_fence_is_not_a_repair() -> None:
    value, repaired = parse_model_json('```json\n{"a": 1}\n```')
    assert value == {"a": 1}
    assert repaired is False


def test_text_around_the_object_is_dropped() -> None:
    value, repaired = parse_model_json('Here is the design:\n{"a": 1}\nHope this helps.')
    assert value == {"a": 1}
    assert repaired is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # a quote inside a value (the real failure: "Expecting ',' delimiter")
        ('{"note": "the "Arab" tribes", "n": 2}', {"note": 'the "Arab" tribes', "n": 2}),
        ('{"a": ["say "x" now", "y"]}', {"a": ['say "x" now', "y"]}),
        # an invalid unicode escape (the real failure: "Invalid \\uXXXX escape")
        ('{"a": "price \\u20 ok"}', {"a": "price \\u20 ok"}),
        ('{"a": "path C:\\Users\\data"}', {"a": "path C:\\Users\\data"}),
        # a raw line break and tab inside a string
        ('{"a": "line one\nline two\tend"}', {"a": "line one\nline two\tend"}),
        # trailing commas
        ('{"a": [1, 2,], "b": {"c": 1,},}', {"a": [1, 2], "b": {"c": 1}}),
    ],
)
def test_the_usual_slips_are_repaired(text: str, expected: object) -> None:
    value, repaired = parse_model_json(text)
    assert value == expected
    assert repaired is True


def test_a_comma_inside_a_string_is_not_a_trailing_comma() -> None:
    value, _ = parse_model_json('{"a": "x,]", "b": 1,}')
    assert value == {"a": "x,]", "b": 1}


def test_a_reply_cut_off_in_the_middle_is_not_completed() -> None:
    with pytest.raises(json.JSONDecodeError):
        parse_model_json('{"a": "text", "b": [1, 2')


def test_an_unreadable_reply_raises_the_error_of_the_original_text() -> None:
    text = "this is not json at all {"
    with pytest.raises(json.JSONDecodeError) as repaired:
        parse_model_json(text)
    with pytest.raises(json.JSONDecodeError) as plain:
        json.loads(strip_fence(text))
    assert str(repaired.value) == str(plain.value)


def test_repair_leaves_valid_json_untouched() -> None:
    text = '{"a": "x \\"q\\" y", "b": [1, 2], "c": {"d": "e"}}'
    assert repair(text) == text


def test_extract_object_without_braces_returns_the_text() -> None:
    assert extract_object("no braces") == "no braces"
    assert extract_object("a {b} c") == "{b}"


def test_damaged_field_names_are_repaired_but_nothing_else() -> None:
    from gtaf_factory.factory_common.json_repair import repair_keys
    from gtaf_factory.schemas.design import TestScenario

    data = {
        "scenario_id": "S1",
        "descri ption": "x",
        "accepptance_criteria_ref": "AC1",
        "lev el": "unit",
        "steps": ["a"],
        "expected_result": "ok",
        "totally_unrelated": 1,
    }
    assert repair_keys(data, TestScenario) == 3
    assert data["description"] == "x"
    assert data["acceptance_criteria_ref"] == "AC1"
    assert data["level"] == "unit"
    assert data["totally_unrelated"] == 1  # unknown and not close to anything: left for validation


def test_a_key_is_not_renamed_over_a_field_that_is_already_there() -> None:
    from gtaf_factory.factory_common.json_repair import repair_keys
    from gtaf_factory.schemas.design import TestScenario

    data = {"description": "real", "descri ption": "dup"}
    assert repair_keys(data, TestScenario) == 0
    assert data["description"] == "real"
