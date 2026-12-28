"""Stories about who may see or change something get the access rules (engineer-task-v10 onward)."""

from __future__ import annotations

import pytest

from gtaf_factory.agents.engineer.context import render_instructions
from gtaf_factory.prompts.engineer.v13 import RULES_ACCESS, TEMPLATE_VERSION, is_access_story
from tests.agents.engineer.context.conftest import budget, story_content
from tests.agents.engineer.context.test_render import render_input


def story(**fields: object) -> dict[str, object]:
    base = dict(story_content())
    base.update(fields)
    return base


@pytest.mark.parametrize(
    "fields",
    [
        {"title": "Require authentication for rubric mutations"},
        {"i_want": "only the owner or an admin to delete a rubric"},
        {"acceptance_criteria": ["An unauthenticated request returns HTTP 401."]},
        {"acceptance_criteria": ["A teacher who is not the owner gets 403 Forbidden."]},
        {"title": "A student can download another student's content", "i_want": "that to stop"},
        {"i_want": "to stay signed in on the whiteboard", "so_that": "my token is renewed"},
        {"acceptance_criteria": ["Logged out users cannot open the data."]},
    ],
)
def test_stories_about_access_are_recognised(fields: dict[str, object]) -> None:
    assert is_access_story(story(**fields))


@pytest.mark.parametrize(
    "fields",
    [
        {
            "title": "Show estimated reading time",
            "i_want": "to see how long an event takes to read",
            "so_that": "I can plan",
            "acceptance_criteria": ["The time is shown under the title.", "It rounds up."],
        },
        {
            "title": "Bookmark an event",
            "i_want": "a bookmark button",
            "so_that": "I can come back",
            "acceptance_criteria": ["A button is on the reading screen."],
        },
    ],
)
def test_other_stories_are_not(fields: dict[str, object]) -> None:
    assert not is_access_story(story(**fields))


def rules_of(story_fields: dict[str, object]) -> str:
    text = render_instructions(render_input(story=story(**story_fields)), budget()).text
    return text[text.index("## 6. Working rules") :]


def test_the_rules_are_added_for_an_access_story_and_say_what_matters() -> None:
    rules = rules_of({"title": "Require authentication for rubric endpoints"})

    assert RULES_ACCESS in rules
    for phrase in (
        "whole class, module or route group",
        "every action, route and HTTP method",
        "find every place that creates that kind of object",
        "Find who calls what you protect",
        "Test every role",
        "do not write a second one",
    ):
        assert phrase in rules, phrase


def test_the_rules_are_not_added_to_other_stories() -> None:
    other = {
        "title": "Show estimated reading time",
        "i_want": "to see how long an event takes to read",
        "so_that": "I can plan",
        "acceptance_criteria": ["The time is shown under the title."],
    }

    assert "Access rules" not in rules_of(other)


def test_the_task_records_version_10() -> None:
    rendered = render_instructions(render_input(), budget())

    assert rendered.template_version == TEMPLATE_VERSION == "engineer-task-v13"
