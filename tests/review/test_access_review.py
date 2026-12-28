"""The Reviewer's rules and model for stories about who may see or change something."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.factory_common.story_kinds import is_access_story
from gtaf_factory.prompts.reviewer import CURRENT_PROMPT_VERSION, render_system_prompt
from tests.failure_paths.conftest import db as db  # noqa: F401
from tests.review.support import ReviewWorld, dumps, findings, pure_context


def test_reviewer_prompt_v9_adds_the_access_checklist_and_the_attempts_to_break_it() -> None:
    v9 = " ".join(render_system_prompt("reviewer-v9").split())
    v8 = " ".join(render_system_prompt("reviewer-v8").split())

    assert CURRENT_PROMPT_VERSION == "reviewer-v11"
    for phrase in (
        "Access changes.",
        "list every route of the changed class and say who may call each one now",
        "A sibling action left open by accident (copy, duplicate, export, restore, bulk, upload,",
        "A rule that locks the owner out of an object another code path created with no owner",
        "inv:owner:",
        "inv:helper:",
        "Try to break it.",
        "three concrete attempts",
    ):
        assert phrase in v9, phrase
        assert phrase not in v8, phrase
    # nothing of v8 was dropped
    assert "The request outranks the story." in v9 and "An adversarial pass" in v9


def story(**fields: Any) -> dict[str, Any]:
    base = dict(pure_context().story)
    base.update(fields)
    return base


def service_for(db: Session, **settings: Any):  # type: ignore[no-untyped-def]
    world = ReviewWorld(db)
    service, _, _ = world.service([dumps(findings("passed"))], **settings)
    return service


ACCESS = story(title="Require authentication for rubric endpoints")
OTHER = story(title="Show the estimated reading time", acceptance_criteria=["A time is shown."])


def test_an_access_story_gets_the_stronger_model_when_one_is_configured(db: Session) -> None:  # noqa: F811
    service = service_for(
        db, reviewer_llm_model="cheap/model", reviewer_llm_model_access="strong/model"
    )

    assert service._model_for(dataclasses.replace(pure_context(), story=ACCESS)) == "strong/model"  # noqa: SLF001


def test_other_stories_keep_the_usual_model(db: Session) -> None:  # noqa: F811
    service = service_for(
        db, reviewer_llm_model="cheap/model", reviewer_llm_model_access="strong/model"
    )

    assert service._model_for(dataclasses.replace(pure_context(), story=OTHER)) == "cheap/model"  # noqa: SLF001


@pytest.mark.parametrize("access", ["", "   "])
def test_without_a_configured_access_model_nothing_changes(db: Session, access: str) -> None:  # noqa: F811
    service = service_for(db, reviewer_llm_model="cheap/model", reviewer_llm_model_access=access)

    assert service._model_for(dataclasses.replace(pure_context(), story=ACCESS)) == "cheap/model"  # noqa: SLF001


def test_a_normal_review_still_records_the_usual_model(db: Session) -> None:  # noqa: F811
    world = ReviewWorld(db)
    service, _, _ = world.service([dumps(findings("passed"))], reviewer_llm_model_access="strong/x")

    result = service.run(world.workflow_id)

    execution = [e for e in world.workflow.agent_executions if e.agent_type == "reviewer"][0]
    assert result.decision == "passed" and execution.model == "fake/reviewer-model"


def test_the_classifier_is_the_one_the_engineer_uses() -> None:
    from gtaf_factory.prompts.engineer import v13

    assert v13.is_access_story is is_access_story
    assert is_access_story(ACCESS) and not is_access_story(OTHER)
