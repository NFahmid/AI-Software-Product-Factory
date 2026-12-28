"""A missing test is reported apart from a defect: the prompt rules (v11) and the counts."""

from __future__ import annotations

import re

import pytest

from gtaf_factory.prompts.reviewer import render_system_prompt, v11
from gtaf_factory.schemas.review import ReviewFindings, blocking_counts, describe_blocking


def flat(version: str) -> str:
    return re.sub(r"\s+", " ", render_system_prompt(version))


def test_v11_no_longer_fails_a_criterion_for_want_of_a_test() -> None:
    old, new = flat("reviewer-v9"), flat("reviewer-v11")

    assert 'the verdict is not "met"; report the gap' in old
    assert 'the verdict is not "met"; report the gap' not in new
    assert "a required test that is missing" not in new
    assert 'A missing required test goes in "test_gaps" with "blocking": true' not in new
    for rule in (
        "Missing tests are not defects.",
        "report the suspected fault as an issue",
        "Never ask for a test that estimates layout, text width or timing by arithmetic.",
        "Claims about a library, framework, browser or tool.",
        "Faults that only show when the page or app runs.",
    ):
        assert rule in new, rule
    # nothing else of v9 was dropped
    for kept in ("Access changes.", "Try to break it.", "The request outranks the story."):
        assert kept in new, kept


def test_the_example_follows_the_new_rules() -> None:
    example = ReviewFindings.model_validate(v11.EXAMPLE_OUTPUT)

    assert example.blocking_issues and not any(g.blocking for g in example.test_gaps)
    assert describe_blocking(v11.EXAMPLE_OUTPUT) == "1 defect"


@pytest.mark.parametrize(
    ("content", "counts", "text"),
    [
        ({}, (0, 0), "nothing"),
        (
            {
                "blocking_issues": [{"category": "functional"}, {"category": "test_gap"}],
                "test_gaps": [{"blocking": True}, {"blocking": False}],
                "security_concerns": [{"blocking": True}, {"blocking": False}],
            },
            (2, 2),
            "2 defects, 2 missing tests",
        ),
        # review/1: plain strings
        ({"blocking_issues": ["x"], "test_gaps": ["y"]}, (1, 0), "1 defect"),
    ],
)
def test_defects_and_missing_tests_are_counted_apart(
    content: dict[str, object], counts: tuple[int, int], text: str
) -> None:
    assert blocking_counts(content) == counts
    assert describe_blocking(content) == text
