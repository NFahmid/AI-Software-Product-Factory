"""A story must account for every part of the user's request (requirements, coverage, existing)."""

from __future__ import annotations

from typing import Any

import pytest

from gtaf_factory.orchestrator.validation.request_coverage_validator import (
    validate_request_coverage,
)
from gtaf_factory.schemas.user_story import UserStoryArtefact

CRITERIA = [
    "A bookmark button is on the reading screen.",
    "A Bookmarks screen lists saved events.",
    "A note box is on the reading screen.",
]


def _req(rid: str, status: str = "covered", covered_by: list[int] | None = None, **more: Any):
    base: dict[str, Any] = {
        "id": rid,
        "text": f"requirement {rid}",
        "source_quote": f"quote {rid}",
        "status": status,
        "covered_by": covered_by if covered_by is not None else [],
        "reason": "",
    }
    base.update(more)
    return base


def _story(requirements: list[dict[str, Any]] | None, **more: Any) -> dict[str, Any]:
    story: dict[str, Any] = {
        "acceptance_criteria": CRITERIA,
        "open_questions": [],
        "requirements": requirements if requirements is not None else [],
    }
    story.update(more)
    return story


def _messages(result) -> list[str]:  # type: ignore[no-untyped-def]
    return [e.message for e in result.errors]


GOOD = [_req("R1", covered_by=[1]), _req("R2", covered_by=[2]), _req("R3", covered_by=[3])]


def test_a_story_that_accounts_for_its_request_passes() -> None:
    assert validate_request_coverage(_story(GOOD)).valid


def test_a_story_with_no_requirements_is_refused_with_the_way_to_fix_it() -> None:
    result = validate_request_coverage(_story([]))
    assert not result.valid
    assert "split it into every separate thing" in _messages(result)[0]


def test_a_covered_requirement_must_name_criteria_that_exist() -> None:
    result = validate_request_coverage(
        _story(
            [_req("R1", covered_by=[]), _req("R2", covered_by=[2, 9]), _req("R3", covered_by=[3])]
        )
    )
    messages = _messages(result)
    assert any("R1 is covered but names no acceptance criterion" in m for m in messages)
    assert any("criterion 9" in m and "has 3" in m for m in messages)


@pytest.mark.parametrize("status", ["out_of_scope", "existing"])
def test_a_requirement_that_is_not_covered_gives_a_reason(status: str) -> None:
    story = _story(
        [_req("R1", covered_by=[1, 2, 3]), _req("R2", status=status, reason="")],
        open_questions=["already there?"],
    )
    result = validate_request_coverage(story)
    assert any("R2" in m and "gives no reason" in m for m in _messages(result))
    fixed = _story(
        [_req("R1", covered_by=[1, 2, 3]), _req("R2", status=status, reason="the user said so")],
        open_questions=["already there?"],
    )
    assert validate_request_coverage(fixed).valid


def test_an_existing_requirement_comes_with_an_open_question() -> None:
    requirements = [
        _req("R1", covered_by=[1, 2, 3]),
        _req("R2", status="existing", reason="NextPreviousButtonWidget in ReadingView.dart"),
    ]
    result = validate_request_coverage(_story(requirements))
    assert any("marked existing" in m for m in _messages(result))
    asked = _story(
        requirements, open_questions=["Previous/Next exist in ReadingView: change them?"]
    )
    assert validate_request_coverage(asked).valid


def test_ids_must_be_unique() -> None:
    result = validate_request_coverage(
        _story([_req("R1", covered_by=[1, 2, 3]), _req("R1", covered_by=[1])])
    )
    assert any("used twice" in m for m in _messages(result))


def test_an_orphan_criterion_is_asked_about_on_earlier_attempts_only() -> None:
    story = _story(
        [_req("R1", covered_by=[1]), _req("R2", covered_by=[2])]
    )  # criterion 3 belongs to none
    strict = validate_request_coverage(story, strict=True)
    assert any("Acceptance criteria 3 belong to no requirement" in m for m in _messages(strict))
    assert validate_request_coverage(story, strict=False).valid  # the last attempt lets it through


def test_the_structural_rules_hold_on_the_last_attempt_too() -> None:
    assert not validate_request_coverage(_story([]), strict=False).valid
    assert not validate_request_coverage(_story([_req("R1", covered_by=[])]), strict=False).valid


def test_the_schema_accepts_requirements_and_older_stories_still_validate() -> None:
    base = {
        "story_id": "US-001",
        "title": "t",
        "as_a": "reader",
        "i_want": "x",
        "so_that": "y",
        "acceptance_criteria": CRITERIA,
        "priority": "medium",
        "source_opportunity_ids": ["OPP-001"],
    }
    assert (
        UserStoryArtefact.model_validate(base).requirements == []
    )  # a story with none still validates
    with_requirements = UserStoryArtefact.model_validate({**base, "requirements": GOOD})
    assert [r.id for r in with_requirements.requirements] == ["R1", "R2", "R3"]
    assert UserStoryArtefact.model_validate(
        {**base, "overlaps": [{"fact_id": "ep:screen:ReadingView", "relation": "exists"}]}
    )
    with pytest.raises(ValueError):
        UserStoryArtefact.model_validate({**base, "requirements": [_req("X1")]})


@pytest.mark.parametrize(
    "reason",
    [
        "This story only ensures logged-in status; role-based restrictions are deferred to a "
        "future story.",
        "Not implemented in this story.",
        "Will be handled in a follow-up story.",
    ],
)
def test_a_requirement_left_out_for_later_is_refused_on_earlier_attempts(reason: str) -> None:
    story = _story([_req("R1", covered_by=[1]), _req("R2", "out_of_scope", reason=reason)])

    result = validate_request_coverage(story)

    assert not result.valid
    joined = " ".join(_messages(result))
    assert "is left out because it is for later" in joined
    assert "build it in this story" in joined


def test_a_requirement_left_out_for_a_real_reason_is_accepted() -> None:
    reason = "The request does not ask for it; it contradicts the sentence about guests."

    story = _story([_req("R1", covered_by=[1]), _req("R2", "out_of_scope", reason=reason)])

    assert validate_request_coverage(story, strict=False).valid
    assert "for later" not in " ".join(_messages(validate_request_coverage(story)))


def test_on_the_last_attempt_a_postponed_requirement_does_not_fail_the_workflow() -> None:
    reason = "Deferred to a future story."
    story = _story([_req("R1", covered_by=[1]), _req("R2", "out_of_scope", reason=reason)])

    assert "for later" not in " ".join(_messages(validate_request_coverage(story, strict=False)))
