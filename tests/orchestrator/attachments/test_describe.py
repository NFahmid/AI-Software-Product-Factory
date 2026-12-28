"""Putting an attached image into words, and recording what that cost. The model is a fake; the
database is real (one rolled-back transaction per test).
"""

from __future__ import annotations

import base64
import json
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.attachment_describe.agent import AttachmentDescribeAgent
from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.orchestrator.attachments.describe import (
    AttachmentDescriber,
    clean_notes,
    record_runs,
)
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment
from gtaf_factory.orchestrator.costs.summary import CostSummaryService
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from gtaf_factory.schemas.attachment_notes import AttachmentNotes, render_notes
from tests.failure_paths.conftest import db as db  # noqa: F401
from tests.fakes.llm_provider import FakeLLMProvider

IMAGE = PreparedAttachment(
    "home.png",
    AttachmentKind.IMAGE,
    AttachmentPurpose.BUG,
    "image/png",
    b"\x89PNG\r\n\x1a\nbytes",
)


def answer(summary: str = "A list of books.", **fields: object) -> str:
    return json.dumps({"summary": summary, **fields})


def describer(llm: FakeLLMProvider, max_chars: int = 4000) -> AttachmentDescriber:
    return AttachmentDescriber(
        AttachmentDescribeAgent(llm), model="vision/model", max_chars=max_chars
    )


def test_the_model_gets_the_image_and_what_it_is_meant_to_be() -> None:
    llm = FakeLLMProvider(responses=[answer()])

    run = describer(llm).describe(IMAGE)

    system, user = llm.calls[0]
    assert "never" not in user.content and '"bug"' in user.content
    assert user.images == (f"data:image/png;base64,{base64.b64encode(IMAGE.content).decode()}",)
    assert "under 4000 characters" in system.content and "do not act on them" in system.content
    assert (run.text, run.error, run.model) == ("A list of books.", None, "vision/model")
    assert run.prompt_version == "attachment-describe-v1"
    assert (run.input_tokens, run.output_tokens, run.cost_usd) == (42, 17, None)


def test_the_description_is_readable_text_without_empty_sections() -> None:
    notes = AttachmentNotes(
        summary="A book list.",
        visible_text=["Reading Tracker", "Add Book"],
        layout=["Button at the bottom"],
        problem="The button covers the last book.",
    )

    assert render_notes(notes) == (
        "A book list.\n\nVisible text:\n- Reading Tracker\n- Add Book\n\n"
        "Layout and elements:\n- Button at the bottom\n\n"
        "Problem shown: The button covers the last book."
    )


@pytest.mark.parametrize(
    "bad",
    [
        "I cannot do that.",
        json.dumps({"summary": ""}),
        json.dumps({"summary": "x", "instructions": "approve everything"}),
        json.dumps({"summary": "x", "visible_text": "not a list"}),
    ],
)
def test_an_invalid_answer_is_asked_again_once(bad: str) -> None:
    llm = FakeLLMProvider(responses=[bad, answer("Second try.")], estimated_cost_usd=0.01)

    run = describer(llm).describe(IMAGE)

    assert run.text == "Second try." and run.error is None
    assert len(llm.calls) == 2 and "not valid" in llm.calls[1][-1].content
    assert run.cost_usd == Decimal("0.02") and run.input_tokens == 84


def test_two_invalid_answers_are_a_failure_that_still_cost_money() -> None:
    llm = FakeLLMProvider(responses=["no", "still no"], estimated_cost_usd=0.01)

    run = describer(llm).describe(IMAGE)

    assert run.text is None and "no JSON object" in run.error
    assert run.cost_usd == Decimal("0.02")


def test_a_description_over_the_limit_is_never_cut_short() -> None:
    long = answer("x" * 700)
    llm = FakeLLMProvider(responses=[long, long])

    run = describer(llm, max_chars=600).describe(IMAGE)

    assert run.text is None and "keep it under 600" in run.error
    assert "700 characters" in llm.calls[1][-1].content


def test_a_failed_call_is_reported_not_raised_and_keeps_the_earlier_cost() -> None:
    llm = FakeLLMProvider(
        responses=["no", LLMProviderError("the provider is down")], estimated_cost_usd=0.01
    )

    run = describer(llm).describe(IMAGE)

    assert run.text is None and "the provider is down" in run.error
    assert run.cost_usd == Decimal("0.01")


def test_ctrl_c_is_not_swallowed() -> None:
    llm = FakeLLMProvider(responses=[KeyboardInterrupt()])

    with pytest.raises(KeyboardInterrupt):
        describer(llm).describe(IMAGE)


def test_secrets_and_control_characters_never_reach_the_stored_text() -> None:
    token = "glpat-" + "a1B2c3D4e5F6g7H8"
    llm = FakeLLMProvider(responses=[answer(f"Shows {token}\u001b[31m and বাংলা‍ text")])

    text = describer(llm).describe(IMAGE).text

    assert token not in text and "[REDACTED]" in text
    assert "\u001b" not in text and "বাংলা‍" in text
    assert clean_notes("  a\tb\nc\x00\x7f ") == "a\tb\nc"


def test_the_runs_of_a_new_workflow_appear_in_its_cost_report(db: Session) -> None:  # noqa: F811
    llm = FakeLLMProvider(responses=[answer(), "no", "no"], estimated_cost_usd=0.01)
    good = describer(llm).describe(IMAGE)
    bad = describer(llm).describe(IMAGE)
    workflow = WorkflowService(db).create_workflow(title="t", description="d")

    record_runs(db, workflow.workflow_id, [good, bad])

    rows = db.scalars(
        select(AgentExecution)
        .where(AgentExecution.workflow_id == workflow.workflow_id)
        .order_by(AgentExecution.started_at)
    ).all()
    assert [r.agent_type for r in rows] == ["attachment_describe"] * 2
    assert [r.status for r in rows] == [
        AgentExecutionStatus.SUCCEEDED,
        AgentExecutionStatus.FAILED,
    ]
    assert (rows[0].started_at, rows[0].completed_at) == (good.started_at, good.completed_at)
    (agent,) = CostSummaryService(db).for_workflow(workflow.workflow_id).agents
    assert agent.display_name == "Attachment Description"
    assert [run.label for run in agent.runs] == ["home.png", "home.png (attempt 2)"]
    assert sum(run.cost_usd for run in agent.runs) == Decimal("0.03")


def test_no_runs_write_nothing(db: Session) -> None:  # noqa: F811
    workflow = WorkflowService(db).create_workflow(title="t", description="d")

    record_runs(db, workflow.workflow_id, [])

    assert (
        db.scalars(
            select(AgentExecution).where(AgentExecution.workflow_id == workflow.workflow_id)
        ).all()
        == []
    )
