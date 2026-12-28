"""The product card shows the user's request next to what the story does about it."""

from __future__ import annotations

import io
import uuid
from typing import Any

from gtaf_factory.cli.format import glyphs_for
from gtaf_factory.cli.product import ProductView
from gtaf_factory.cli.ui.cards import product_markdown, render_product_card
from gtaf_factory.cli.ui.theme import make_console

REQUIREMENTS = [
    {
        "id": "R1",
        "text": "A bookmark button on the reading screen",
        "source_quote": "a bookmark button",
        "status": "covered",
        "covered_by": [1, 2],
        "reason": "",
    },
    {
        "id": "R2",
        "text": "A My notes screen listing all notes",
        "source_quote": 'a "My notes" screen',
        "status": "out_of_scope",
        "covered_by": [],
        "reason": "the story only adds the note box",
    },
    {
        "id": "R3",
        "text": "Previous and Next buttons",
        "source_quote": "Previous and Next",
        "status": "existing",
        "covered_by": [],
        "reason": "NextPreviousButtonWidget in lib/widget/ReadingView.dart",
    },
]


def _view(requirements: list[dict[str, Any]] | None) -> ProductView:
    story: dict[str, Any] = {
        "story_id": "US-001",
        "title": "Bookmarks and notes",
        "acceptance_criteria": ["button is shown", "tapping it saves"],
    }
    if requirements is not None:
        story["requirements"] = requirements
    return ProductView(
        workflow_id=uuid.uuid4(),
        title="t",
        opportunity={"opportunity_id": "OPP-001", "title": "o"},
        opportunity_artefact_id=uuid.uuid4(),
        opportunity_version=1,
        story=story,
        story_artefact_id=uuid.uuid4(),
        story_version=1,
        run=None,
        grounding=None,
    )


def _text(requirements: list[dict[str, Any]] | None) -> str:
    out = io.StringIO()
    make_console(plain=True, file=out, width=140).print(
        render_product_card(_view(requirements), glyphs_for("utf-8"))
    )
    return out.getvalue()


def test_the_card_lists_each_requirement_with_what_the_story_does() -> None:
    text = _text(REQUIREMENTS)
    assert "What you asked for, and what this story does about it" in text
    assert "A bookmark button on the reading screen" in text and "covered" in text
    assert "A My notes screen listing all notes" in text and "NOT in this story" in text
    assert "the story only adds the note box" in text
    assert "already exists" in text and "NextPreviousButtonWidget" in text
    assert "2 of 3 requirements are not built by this story" in text


def test_a_story_with_everything_covered_says_so() -> None:
    text = _text([REQUIREMENTS[0]])
    assert "All 1 requirements are covered." in text
    assert "not built by this story" not in text


def test_an_older_story_without_requirements_still_renders() -> None:
    text = _text(None)
    assert "Acceptance criteria" in text and "What you asked for" not in text


def test_the_markdown_view_has_the_same_table() -> None:
    markdown = product_markdown(_view(REQUIREMENTS))
    assert "### Your request, requirement by requirement" in markdown
    assert "| R2 | A My notes screen listing all notes | NOT in this story |" in markdown
    assert "acceptance criteria 1, 2" in markdown
    assert "requirement by requirement" not in product_markdown(_view(None))
