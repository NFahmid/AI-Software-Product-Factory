"""The PM asks about the parts of the request that can be built more than one way."""

from __future__ import annotations

import io
import json
import uuid
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.agents.pm.input import ProblemStatementInput, RepoProfileContext
from gtaf_factory.cli.format import glyphs_for
from gtaf_factory.cli.product import ProductView
from gtaf_factory.cli.ui.cards import render_product_card
from gtaf_factory.cli.ui.theme import make_console
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.pm.exceptions import PMGenerationFailedError
from gtaf_factory.orchestrator.pm.service import PMAgentService
from gtaf_factory.orchestrator.validation.ambiguity_validator import (
    ambiguous_sentences,
    validate_ambiguity,
)
from gtaf_factory.prompts.pm import CURRENT_PROMPT_VERSION, render_system_prompt
from tests.failure_paths.conftest import db as db  # noqa: F401
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_pm_agent_service import (
    VALID_OPPORTUNITY,
    VALID_STORY,
    make_problem_statement_artefact,
    make_workflow,
)

REQUEST = (
    "Only logged-in users with the right role should be able to see or change this information. "
    "Admins manage classes, sections, subjects and assignments; teachers and students may only "
    "see what concerns them. The pages must keep working."
)
SENTENCE = (
    "Admins manage classes, sections, subjects and assignments; teachers and students may only "
    "see what concerns them."
)

QUESTION = (
    f'AMBIGUOUS: "{SENTENCE}" - I assumed a teacher sees only the students of the sections they '
    "teach; the other reading is every student in the school. Which do you want?"
)


def test_the_sentences_that_leave_a_rule_open_are_found() -> None:
    found = dict(ambiguous_sentences(REQUEST))

    assert any("right role" in s for s in found)
    assert SENTENCE in found
    assert found[SENTENCE] == "who counts as concerned"
    assert not any("pages must keep working" in s for s in found)


@pytest.mark.parametrize(
    "request_text",
    [
        "Show the estimated reading time under the event title.",
        "A bookmark button is on the reading screen and saves the event.",
        "",
    ],
)
def test_a_clear_request_has_nothing_to_ask(request_text: str) -> None:
    assert ambiguous_sentences(request_text) == []
    assert validate_ambiguity({"open_questions": []}, request_text).valid


def test_a_story_that_does_not_ask_is_refused_with_the_form_of_the_question() -> None:
    result = validate_ambiguity({"open_questions": []}, REQUEST)

    assert not result.valid
    messages = " ".join(e.message for e in result.errors)
    assert 'AMBIGUOUS: "<the sentence, quoted>"' in messages
    assert "see what concerns them" in messages
    assert {e.path for e in result.errors} == {"open_questions"}


def test_a_question_that_quotes_the_sentence_answers_it() -> None:
    right_role = (
        'AMBIGUOUS: "Only logged-in users with the right role should be able to see or change '
        'this information." - I assumed admin, teacher and student; the other reading is only '
        "admins. Which do you want?"
    )

    assert validate_ambiguity({"open_questions": [QUESTION, right_role]}, REQUEST).valid


def test_an_unrelated_or_unmarked_question_does_not_count() -> None:
    questions = ["Should the page be blue?", "Which students? " + SENTENCE]

    result = validate_ambiguity({"open_questions": questions}, REQUEST)

    assert not result.valid  # the second one is not marked AMBIGUOUS


def test_the_last_attempt_does_not_insist() -> None:
    assert validate_ambiguity({"open_questions": []}, REQUEST, strict=False).valid


def test_prompt_v7_adds_rule_15_and_keeps_v6() -> None:
    v7 = render_system_prompt("pm-v7")
    v6 = render_system_prompt("pm-v6")

    # every later version keeps the rule (the current one is newer than v7)
    assert "15. Ambiguity" in render_system_prompt(CURRENT_PROMPT_VERSION)
    assert "15. Ambiguity" in v7 and "AMBIGUOUS:" in v7 and "Never settle an ambiguous" in v7
    assert "15. Ambiguity" not in v6
    assert "14. Features that already exist" in v7 and "13. Requirements" in v7


def test_the_card_shows_the_questions_as_a_decision_for_the_approver() -> None:
    story: dict[str, Any] = {
        "story_id": "US-001",
        "title": "Protect school data",
        "acceptance_criteria": ["a", "b"],
        "open_questions": [QUESTION, "Is the archive endpoint real?"],
    }
    view = ProductView(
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
    out = io.StringIO()
    make_console(plain=True, file=out, width=160).print(
        render_product_card(view, glyphs_for("utf-8"))
    )
    text = out.getvalue()

    assert "Your decision: your request can be read more than one way" in text
    assert text.index("Your decision") < text.index("Open questions")
    assert "the other reading is every student in the school" in text
    assert "Is the archive endpoint real?" in text


# ----- the PM service ------------------------------------------------------------------------

REQUIREMENTS = [
    {
        "id": "R1",
        "text": "Only logged-in users with the right role see the information",
        "source_quote": "right role",
        "status": "covered",
        "covered_by": [1],
        "reason": "",
    },
    {
        "id": "R2",
        "text": "Teachers and students see only what concerns them",
        "source_quote": "see what concerns them",
        "status": "covered",
        "covered_by": [2],
        "reason": "",
    },
]
ROLE_QUESTION = (
    'AMBIGUOUS: "Only logged-in users with the right role should be able to see or change this '
    'information." - I assumed admin, teacher and student; the other reading is only admins. '
    "Which do you want?"
)


def answer(**story_fields: Any) -> str:
    story = {**VALID_STORY, **story_fields}
    return json.dumps({"opportunity": VALID_OPPORTUNITY, "user_story": story})


def profile() -> RepoProfileContext:
    return RepoProfileContext(
        project_path="g/p",
        branch="main",
        commit_sha="a" * 40,
        languages=("Python",),
        summary="s",
        features=(),
        constraints=(),
        reference={"profile_id": "p", "commit_sha": "a" * 40},
    )


def run(db: Session, responses: list[str], retries: int = 2):  # type: ignore[no-untyped-def]
    artefacts = ArtefactService(db)
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    fake = FakeLLMProvider(responses=responses)
    service = PMAgentService(
        db,
        PMAgent(fake),
        config=Settings(pm_max_validation_retries=retries),
        sleep=lambda _seconds: None,
    )
    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="Protect school data", description=REQUEST),
        research_artefact_id=research.artefact_id,
        repo_profile=profile(),
    )
    return result, fake


def test_with_a_profile_a_story_that_ignores_the_ambiguity_is_sent_back(db: Session) -> None:  # noqa: F811
    unasked = answer(requirements=REQUIREMENTS)
    asked = answer(requirements=REQUIREMENTS, open_questions=[QUESTION, ROLE_QUESTION])

    result, fake = run(db, [unasked, asked])

    assert result.attempts == 2
    feedback = fake.calls[1][-1].content
    assert "AMBIGUOUS:" in feedback and "see what concerns them" in feedback
    stored = result.user_story_artefact
    assert stored.type is ArtefactType.USER_STORY
    assert stored.content["open_questions"] == [QUESTION, ROLE_QUESTION]


def test_with_a_profile_a_story_without_requirements_is_sent_back(db: Session) -> None:  # noqa: F811
    bare = answer(open_questions=[QUESTION, ROLE_QUESTION])
    good = answer(requirements=REQUIREMENTS, open_questions=[QUESTION, ROLE_QUESTION])

    result, fake = run(db, [bare, good])

    assert result.attempts == 2
    assert "List the user's request as requirements" in fake.calls[1][-1].content


def test_the_last_attempt_accepts_a_story_whose_only_fault_is_the_ambiguity(db: Session) -> None:  # noqa: F811
    unasked = answer(requirements=REQUIREMENTS)

    result, _ = run(db, [unasked, unasked, unasked], retries=2)

    assert result.attempts == 3


def test_a_story_that_never_accounts_for_the_request_fails_even_on_the_last_attempt(
    db: Session,  # noqa: F811
) -> None:
    with pytest.raises(PMGenerationFailedError):
        run(db, [answer()] * 3, retries=2)


def test_without_a_profile_only_the_schema_is_checked(db: Session) -> None:  # noqa: F811
    artefacts = ArtefactService(db)
    workflow = make_workflow(db)
    research = make_problem_statement_artefact(db, artefacts, workflow)
    service = PMAgentService(
        db,
        PMAgent(FakeLLMProvider(responses=[answer()])),
        config=Settings(pm_max_validation_retries=2),
        sleep=lambda _seconds: None,
    )

    result = service.run(
        workflow.workflow_id,
        ProblemStatementInput(title="Protect school data", description=REQUEST),
        research_artefact_id=research.artefact_id,
    )

    assert result.attempts == 1
