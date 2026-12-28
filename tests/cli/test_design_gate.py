"""The design: shown in full, and the optional gate a person can turn on in the main menu.

Real screens, driver, services, policy engine and database; only the language model is fake (see
``tests/cli/conftest.py``). With the gate off the workflow goes straight on, as it always did; with
it on the workflow stops at ``DESIGN_COMPLETE`` until a person approves, rejects or sends it back.
"""

from __future__ import annotations

import io
import json

import pytest
from sqlalchemy import select

from gtaf_factory.cli.format import UNICODE_GLYPHS as UNICODE
from gtaf_factory.cli.screens.main_menu import run_main_menu
from gtaf_factory.cli.settings import CONFIG_DESIGN_APPROVAL, design_approval_enabled, read_config
from gtaf_factory.cli.ui.design_card import render_design_card
from gtaf_factory.cli.ui.stage_cards import render_review
from gtaf_factory.cli.ui.theme import make_console
from gtaf_factory.database.models.approval import Approval, ApprovalDecision, ApprovalType
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from tests.cli.conftest import ACTOR
from tests.cli.support import ENTER
from tests.cli.test_flows import (
    APPROVE,
    approvals,
    create_via_screen,
    run_new,
    workflow_of,
)
from tests.test_graph_api_integration import (
    VALID_STORY,
    valid_design_response,
    valid_pm_response,
)

# The design gate's menu (digit shortcuts).
D_APPROVE, D_REVISE, D_REJECT, D_JSON, D_MARKDOWN, D_LATER = "1", "2", "3", "4", "5", "6"


def revised_design_response() -> str:
    content = json.loads(valid_design_response())
    content["feature_overview"] = "REVISED: " + content["feature_overview"]
    return json.dumps(content)


def design_rows(db, workflow) -> list[Approval]:  # type: ignore[no-untyped-def]
    return [a for a in approvals(db, workflow) if a.approval_type == ApprovalType.DESIGN_APPROVAL]


def render(renderable) -> str:  # type: ignore[no-untyped-def]
    buffer = io.StringIO()
    make_console(file=buffer, width=250).print(renderable)
    return buffer.getvalue()


# ----- the design, in full ---------------------------------------------------------------------


def test_the_design_is_shown_in_full_even_with_the_gate_off(make_ctx, llm, db, terminal) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        responses=[valid_pm_response(), valid_design_response()],
    )
    run_new(ctx)

    assert workflow_of(db).current_state == WorkflowState.READY_FOR_IMPLEMENTATION
    for heading in (
        "Feature overview",
        "Requirement coverage",
        "User journey",
        "Components",
        "Interaction behaviour",
        "Error handling",
        "Test scenarios",
        "Assumptions",
        "Evidence and traceability",
    ):
        assert heading in terminal.output, heading
    assert design_rows(db, workflow_of(db)) == []  # no gate: no decision was asked for


def test_every_component_field_and_scenario_step_is_on_the_card() -> None:
    design = json.loads(valid_design_response())
    component = design["components"][0]
    text = render(render_design_card(design, VALID_STORY, UNICODE, version=2))

    assert component["name"] in text and component["purpose"] in text
    for field in ("responsibilities", "inputs", "outputs", "dependencies"):
        for item in component[field]:
            assert item in text, (field, item)
    scenario = design["test_scenarios"][0]
    for step in scenario["steps"]:
        assert step in text
    assert scenario["expected_result"] in text
    assert "Design v2" in text


def test_an_acceptance_criterion_no_scenario_cites_is_called_out() -> None:
    design = json.loads(valid_design_response())
    story = {**VALID_STORY, "acceptance_criteria": [*VALID_STORY["acceptance_criteria"], "Extra"]}
    text = render(render_design_card(design, story, UNICODE))
    assert "no test scenario" in text
    assert "1/2 acceptance criteria" in text


def test_a_revision_the_person_asked_for_is_named_on_the_card() -> None:
    design = json.loads(valid_design_response())
    text = render(
        render_design_card(design, VALID_STORY, UNICODE, revision_comments=["use a simpler layout"])
    )
    assert "Revision 1 asked for: use a simpler layout" in text


# ----- the gate --------------------------------------------------------------------------------


def test_with_the_gate_on_the_workflow_waits_for_the_person(make_ctx, llm, db, terminal) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        D_LATER,
        responses=[valid_pm_response(), valid_design_response()],
        design_approval=True,
    )
    run_new(ctx)

    workflow = workflow_of(db)
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE  # not moved on by itself
    assert design_rows(db, workflow) == []  # "decide later" decided nothing
    assert "waiting for your design decision" in terminal.output
    assert "Feature overview" in terminal.output  # the gate showed the design


def test_approving_records_the_actor_and_moves_on(make_ctx, llm, db) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        D_APPROVE,
        ENTER,  # no comment
        responses=[valid_pm_response(), valid_design_response()],
        design_approval=True,
    )
    run_new(ctx)

    workflow = workflow_of(db)
    (decision,) = design_rows(db, workflow)
    assert decision.decision == ApprovalDecision.APPROVED
    assert decision.approved_by == ACTOR
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION


def test_rejecting_ends_the_workflow(make_ctx, llm, db) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        D_REJECT,
        "wrong approach",
        ENTER,
        "y",
        ENTER,
        responses=[valid_pm_response(), valid_design_response()],
        design_approval=True,
    )
    run_new(ctx)

    workflow = workflow_of(db)
    (decision,) = design_rows(db, workflow)
    assert decision.decision == ApprovalDecision.REJECTED
    assert decision.comment == "wrong approach"
    assert workflow.current_state == WorkflowState.CANCELLED


def test_a_revision_needs_a_comment_and_runs_the_design_agent_again(
    make_ctx, llm, db, terminal
) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        D_REVISE,
        ENTER,  # an empty comment is refused
        "make the empty state friendlier",
        ENTER,
        D_LATER,  # the revised design comes back to the gate
        responses=[valid_pm_response(), valid_design_response(), revised_design_response()],
        design_approval=True,
    )
    run_new(ctx)

    workflow = workflow_of(db)
    (decision,) = design_rows(db, workflow)
    assert decision.decision == ApprovalDecision.REVISION_REQUESTED
    assert decision.comment == "make the empty state friendlier"
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE

    # The same Design, now at version 2 (never a second Design lineage).
    versions = db.scalars(
        select(Artefact.version)
        .where(Artefact.workflow_id == workflow.workflow_id, Artefact.type == ArtefactType.DESIGN)
        .order_by(Artefact.version)
    ).all()
    assert list(versions) == [1, 2]

    # The agent was shown its previous design and the person's words, as data.
    prompt = "\n".join(message.content for message in llm.calls[-1])
    assert "# Revision requested" in prompt
    assert "make the empty state friendlier" in prompt
    assert "REVISED: " in terminal.output  # the gate showed the new version
    assert "Revision 1 asked for: make the empty state friendlier" in terminal.output


def test_an_approved_revision_moves_on(make_ctx, llm, db) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        D_REVISE,
        "tighter wording",
        ENTER,
        D_APPROVE,
        ENTER,
        responses=[valid_pm_response(), valid_design_response(), revised_design_response()],
        design_approval=True,
    )
    run_new(ctx)

    workflow = workflow_of(db)
    assert workflow.current_state == WorkflowState.READY_FOR_IMPLEMENTATION
    kinds = [d.decision for d in design_rows(db, workflow)]
    assert ApprovalDecision.REVISION_REQUESTED in kinds and ApprovalDecision.APPROVED in kinds


def test_end_of_input_at_the_design_gate_never_decides(make_ctx, llm, db) -> None:
    ctx = create_via_screen(
        make_ctx,
        llm,
        APPROVE,
        ENTER,
        responses=[valid_pm_response(), valid_design_response()],
        design_approval=True,
    )  # the keyboard closes before the design gate is answered
    with pytest.raises(EOFError):
        run_new(ctx)

    workflow = workflow_of(db)
    assert design_rows(db, workflow) == []
    assert workflow.current_state == WorkflowState.DESIGN_COMPLETE


# ----- the main-menu switch --------------------------------------------------------------------


def test_the_menu_entry_says_what_it_will_do(make_ctx, terminal) -> None:
    from gtaf_factory.cli.screens.main_menu import toggle_design_approval

    ctx = make_ctx()
    toggle_design_approval(ctx)
    assert ctx.design_approval is True and "Design approval is ON" in terminal.output
    toggle_design_approval(ctx)
    assert ctx.design_approval is False and "Design approval is off" in terminal.output


def test_choosing_it_flips_the_switch_and_saves_it(make_ctx, tmp_path, terminal) -> None:
    assert not design_approval_enabled(tmp_path)

    # Toggles & settings ("5") -> Design approval gate ("2") -> Back ("\x1b") -> Quit ("7")
    first = make_ctx("5", "2", "\r", "7")
    run_main_menu(first, show_header=False)
    assert first.design_approval is True
    assert read_config(tmp_path)[CONFIG_DESIGN_APPROVAL] == "on"
    assert design_approval_enabled(tmp_path)

    second = make_ctx("5", "2", "\r", "7")
    second.design_approval = True
    run_main_menu(second, show_header=False)
    assert second.design_approval is False
    assert read_config(tmp_path)[CONFIG_DESIGN_APPROVAL] == "off"
    assert not design_approval_enabled(tmp_path)


# ----- the review, in full ---------------------------------------------------------------------


def review_v2() -> dict:
    return {
        "schema_version": "review/2",
        "review_id": "REV-001",
        "decision": "changes_required",
        "summary": "The streak resets on a missed day, but the weekend rule is untested.",
        "iteration": 2,
        "source_design_version": 1,
        "source_engineering_run_version": 2,
        "source_ci_result_version": 2,
        "criteria_results": [
            {
                "criterion_id": "AC1",
                "verdict": "met",
                "evidence": "reset_streak() is called from the scheduler",
                "evidence_refs": ["app/streak.py:12-20"],
            },
            {
                "criterion_id": "AC2",
                "verdict": "not_met",
                "evidence": "no handling of a missed weekend",
                "evidence_refs": [],
            },
        ],
        "blocking_issues": [
            {
                "id": "B1",
                "category": "functional",
                "severity": "high",
                "description": "A missed weekend resets the streak although the rule exempts it.",
                "location": "app/streak.py:42",
                "suggested_fix": "Skip days listed in the exempt calendar before resetting.",
            }
        ],
        "non_blocking_issues": [],
        "test_gaps": [
            {
                "id": "T1",
                "behaviour": "the weekend exemption has no test at all",
                "criterion_id": "AC2",
                "blocking": True,
                "suggested_test": "a Friday read then Monday read keeps the streak at 2",
            }
        ],
        "security_concerns": [],
        "independence": {
            "policy": "prefer_different",
            "reviewer_provider": "openrouter",
            "reviewer_model": "model-a",
            "engineering_provider": "openrouter",
            "engineering_model": "model-b",
            "same_provider": True,
            "same_model": False,
        },
    }


def test_the_review_card_shows_the_whole_judgement() -> None:
    criteria = ["A read keeps the streak", "A missed weekend keeps the streak"]
    text = render(render_review(review_v2(), UNICODE, criteria))

    assert "Blocking: 1 defect" in text
    assert "the weekend rule is untested" in text  # the summary, in full
    assert "A missed weekend keeps the streak" in text  # the criterion each verdict is about
    assert "no handling of a missed weekend" in text  # the evidence
    assert "app/streak.py:12-20" in text
    assert "Skip days listed in the exempt calendar" in text  # the suggested fix
    assert "Friday read then Monday read" in text  # the suggested test
    assert "Reviewed by" in text and "model-a" in text and "a different model" in text
    assert "design v1" in text and "engineering run v2" in text


def test_the_review_card_still_renders_a_review_written_under_review_1() -> None:
    review = {
        "review_id": "REV-001",
        "decision": "passed",
        "summary": "Fine.",
        "blocking_issues": [],
        "non_blocking_issues": ["rename a variable"],
        "test_gaps": ["no test for empty input"],
        "security_concerns": [],
    }
    text = render(render_review(review, UNICODE))
    assert "rename a variable" in text and "no test for empty input" in text
    assert "goes on to the Draft MR" in text
