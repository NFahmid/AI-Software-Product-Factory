from __future__ import annotations

import hashlib
from typing import Any

import pytest

from gtaf_factory.agents.engineer.context import (
    AssembledContext,
    ContextStrategy,
    ContextTooLargeError,
    NoReviewFeedbackError,
    ReviewSource,
    build_coding_task,
)
from tests.agents.engineer.context.conftest import budget, inputs, repository, review_source


def build(
    iteration: int = 1, reviews: list[ReviewSource] | None = None, **kwargs: Any
) -> AssembledContext:
    defaults: dict[str, Any] = {
        "model": "m",
        "provider": "p",
        "timeout_seconds": 90,
        "budget": budget(),
    }
    defaults.update(kwargs)
    return build_coding_task(inputs(iteration, reviews), repository(), **defaults)


def test_builds_a_complete_task_and_manifest() -> None:
    assembled = build(validation_commands=["pytest -q"])
    task, manifest = assembled.task, assembled.manifest
    assert task.task_id == "wf-1-it1" and task.story_id == "US-001" and task.design_id == "DS-001"
    assert task.design_spec_ref == "artefact:design-id@v3"
    assert task.acceptance_criteria == [
        "The session moves to the selected date.",
        "A past date cannot be selected.",
    ]
    assert task.validation_commands == ["pytest -q"] and task.timeout_seconds == 90
    assert task.repository_metadata is not None and task.repository_metadata.name == "demo-repo"
    assert manifest.story.version == 2 and manifest.design.version == 3
    assert manifest.instructions_sha256 == hashlib.sha256(task.instructions.encode()).hexdigest()
    assert manifest.estimated_tokens == (len(task.instructions) + 3) // 4
    assert manifest.repository["name"] == "demo-repo"


def test_instructions_carry_no_edge_whitespace_so_the_hash_matches() -> None:
    text = build().task.instructions
    assert text == text.strip()


def test_iteration_two_pulls_feedback_from_the_latest_review_only() -> None:
    reviews = [review_source(2, blocking=["fix B"], test_gaps=[], age_minutes=5)]
    assembled = build(2, reviews)
    assert assembled.task.previous_review_feedback == ["[blocking] fix B"]
    assert assembled.manifest.review is not None
    assert assembled.manifest.review.content_hash == "hash-2"


def test_iteration_two_without_reviews_raises() -> None:
    with pytest.raises(NoReviewFeedbackError):
        build(2, [])


def test_strategy_changes_what_is_included_and_is_recorded() -> None:
    reviews = [review_source(1, non_blocking=["tidy imports"])]
    default = build(2, reviews)
    wider = build(
        2, reviews, strategy=ContextStrategy(name="wide", include_non_blocking_issues=True)
    )
    assert "tidy imports" not in default.task.instructions
    assert "tidy imports" in wider.task.instructions
    assert default.manifest.strategy == "default-v1" and wider.manifest.strategy == "wide"


def test_required_sections_over_budget_raise_through_the_builder() -> None:
    with pytest.raises(ContextTooLargeError):
        build(budget=budget(design_max_chars=50))


def test_same_inputs_same_bytes() -> None:
    assert build().task.instructions.encode() == build().task.instructions.encode()
    assert build().manifest.instructions_sha256 == build().manifest.instructions_sha256
