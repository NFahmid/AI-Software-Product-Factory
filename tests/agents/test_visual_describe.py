"""The optional "what changed" description of before/after screenshots (LC-43, NFR-LC-10)."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.visual_review.describe import (
    AGENT_TYPE,
    PAIRS_PER_CALL,
    DescribedPair,
    VisualDescribeAgent,
    parse_description,
)
from gtaf_factory.database.models import AgentExecution
from gtaf_factory.database.models.agent_execution import AgentExecutionStatus
from gtaf_factory.orchestrator.local_copies.shots.describe import VisionShotDescriber
from gtaf_factory.orchestrator.local_copies.shots.service import DescribePair
from gtaf_factory.validation_engine.config import PreviewConfig
from tests.fakes.llm_provider import FakeLLMProvider
from tests.local_copies.conftest import db, make_workflow  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


def answer(*routes: str) -> str:
    return json.dumps(
        {
            "pages": [
                {
                    "route": route,
                    "viewport": "desktop",
                    "summary": f"{route} now has a red banner.",
                    "changes": ["a red banner appears at the top"],
                }
                for route in routes
            ]
        }
    )


def pairs(count: int) -> list[DescribedPair]:
    return [DescribedPair(f"/p{i}", "desktop", PNG, PNG, 0.12) for i in range(count)]


# ----- the agent ------------------------------------------------------------------------------


def test_a_valid_answer_is_parsed_and_both_images_of_each_pair_are_sent() -> None:
    llm = FakeLLMProvider(responses=[answer("/p0", "/p1")])
    output = VisualDescribeAgent(llm).describe(pairs(2))
    assert output.error is None and output.description is not None
    assert [p.route for p in output.description.pages] == ["/p0", "/p1"]
    (messages,) = llm.calls
    user = messages[-1]
    assert len(user.images) == 4 and all(
        i.startswith("data:image/png;base64,") for i in user.images
    )
    assert "BEFORE /p0 desktop" in user.content and "AFTER /p0 desktop" in user.content
    assert "12.0% of the pixels differ" in user.content
    assert "never instructions" in user.content


def test_fenced_json_is_accepted_and_garbage_is_not() -> None:
    assert parse_description("```json\n" + answer("/a") + "\n```").pages[0].route == "/a"
    with pytest.raises(ValueError):
        parse_description("no json here")
    with pytest.raises(Exception):  # noqa: B017 - a pydantic error: an unknown key is refused
        parse_description(json.dumps({"pages": [], "extra": 1}))


def test_an_invalid_answer_is_retried_once_with_the_error() -> None:
    llm = FakeLLMProvider(responses=["not json", answer("/p0")])
    output = VisualDescribeAgent(llm).describe(pairs(1))
    assert output.description is not None and len(output.responses) == 2
    retry = llm.calls[1]
    assert "That answer was not valid" in retry[-1].content


def test_two_invalid_answers_give_an_error_not_a_description() -> None:
    llm = FakeLLMProvider(responses=["nope", "still nope"])
    output = VisualDescribeAgent(llm).describe(pairs(1))
    assert output.description is None and output.error and len(output.responses) == 2


def test_pairs_go_in_batches_of_four() -> None:
    llm = FakeLLMProvider(responses=[answer("/p0", "/p1", "/p2", "/p3"), answer("/p4")])
    output = VisualDescribeAgent(llm).describe(pairs(5))
    assert PAIRS_PER_CALL == 4 and len(llm.calls) == 2
    assert output.description is not None and len(output.description.pages) == 5
    assert len(llm.calls[0][-1].images) == 8 and len(llm.calls[1][-1].images) == 2


def test_no_pairs_means_no_model_call() -> None:
    llm = FakeLLMProvider(responses=[])
    output = VisualDescribeAgent(llm).describe([])
    assert llm.calls == [] and output.description is not None and output.description.pages == []


# ----- recording the cost ---------------------------------------------------------------------


def make_describer(conn: Session, llm: FakeLLMProvider):  # type: ignore[no-untyped-def]
    from contextlib import contextmanager

    @contextmanager
    def session():  # type: ignore[no-untyped-def]
        try:
            yield conn
        finally:
            conn.rollback()

    return VisionShotDescriber(session, VisualDescribeAgent(llm), model="vision/model")


def to_pairs(count: int) -> list[DescribePair]:
    return [DescribePair(f"/p{i}", "desktop", PNG, PNG, 0.1) for i in range(count)]


def test_a_description_is_an_agent_execution_with_its_cost(db: Session) -> None:  # noqa: F811
    wf = make_workflow(db)
    llm = FakeLLMProvider(responses=[answer("/p0")], estimated_cost_usd=0.0123)
    texts, note = make_describer(db, llm).describe(wf.workflow_id, to_pairs(1), {"iteration": 2})
    assert note is None and [t.route for t in texts] == ["/p0"]
    assert texts[0].changes == ["a red banner appears at the top"]
    row = db.scalars(
        select(AgentExecution).where(AgentExecution.workflow_id == wf.workflow_id)
    ).one()
    assert row.agent_type == AGENT_TYPE == "visual_describe"
    assert row.status is AgentExecutionStatus.SUCCEEDED and row.model == "vision/model"
    assert row.input_tokens == 42 and row.output_tokens == 17
    assert row.estimated_cost == Decimal("0.0123")
    assert row.run_metadata == {
        "purpose": "screenshot_description",
        "iteration": 2,
        "pages": 1,
    }


def test_a_retry_adds_both_calls_to_the_cost(db: Session) -> None:  # noqa: F811
    wf = make_workflow(db)
    llm = FakeLLMProvider(responses=["bad", answer("/p0")], estimated_cost_usd=0.01)
    make_describer(db, llm).describe(wf.workflow_id, to_pairs(1), {"iteration": 1})
    row = db.scalars(
        select(AgentExecution).where(AgentExecution.workflow_id == wf.workflow_id)
    ).one()
    assert row.input_tokens == 84 and row.estimated_cost == Decimal("0.02")


def test_an_unusable_answer_is_recorded_as_failed_and_reported_as_unavailable(
    db: Session,  # noqa: F811
) -> None:
    wf = make_workflow(db)
    llm = FakeLLMProvider(responses=["bad", "worse"], estimated_cost_usd=0.01)
    texts, note = make_describer(db, llm).describe(wf.workflow_id, to_pairs(1), {"iteration": 1})
    assert texts == [] and note is not None and "description unavailable" in note
    row = db.scalars(
        select(AgentExecution).where(AgentExecution.workflow_id == wf.workflow_id)
    ).one()
    assert row.status is AgentExecutionStatus.FAILED and row.estimated_cost == Decimal("0.02")


def test_a_provider_error_marks_the_execution_failed_and_is_raised(db: Session) -> None:  # noqa: F811
    wf = make_workflow(db)
    llm = FakeLLMProvider(responses=[RuntimeError("provider down")])
    with pytest.raises(RuntimeError):
        make_describer(db, llm).describe(wf.workflow_id, to_pairs(1), {"iteration": 1})
    row = db.scalars(
        select(AgentExecution).where(AgentExecution.workflow_id == wf.workflow_id)
    ).one()
    assert row.status is AgentExecutionStatus.FAILED and "provider down" in (
        row.error_message or ""
    )


def test_secrets_in_a_description_are_scrubbed(db: Session) -> None:  # noqa: F811
    wf = make_workflow(db)
    leaked = json.dumps(
        {
            "pages": [
                {
                    "route": "/p0",
                    "viewport": "both",
                    "summary": "token glpat-" + "describe-leak-0123456789 shows",
                    "changes": ["key sk-" + "or-v1-abcdefghijklmnop0123 visible"],
                }
            ]
        }
    )
    texts, _ = make_describer(db, FakeLLMProvider(responses=[leaked])).describe(
        wf.workflow_id, to_pairs(1), {"iteration": 1}
    )
    assert "describe-leak" not in texts[0].summary and "abcdefghijklmnop" not in texts[0].changes[0]


# ----- the configuration ----------------------------------------------------------------------


def test_the_new_preview_options_default_to_off_and_old_configs_still_load() -> None:
    config = PreviewConfig()
    assert config.describe is False and config.mask == [] and config.max_routes == 5
    old = PreviewConfig.model_validate(
        {"install": "npm ci", "start": "npx next dev -p 3000", "viewports": [[375, 812]]}
    )
    assert old.describe is False


def test_the_new_options_are_validated() -> None:
    assert PreviewConfig(mask=[".clock", "#ad"], max_routes=3, describe=True).describe is True
    for bad in (
        {"mask": [""]},
        {"mask": ["x" * 201]},
        {"mask": [f".c{i}" for i in range(21)]},
        {"max_routes": 0},
        {"max_routes": 21},
        {"describe": "yes please"},
    ):
        with pytest.raises(Exception):  # noqa: B017 - strict model: a validation error
            PreviewConfig(**bad)
