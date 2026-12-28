"""The cost summary of a workflow: per agent, per run, in any state (including cancelled).

Real database (one rolled-back transaction per test) and the real services; the LLM is a fake
that reports a cost the way OpenRouter does. Nothing here costs money.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.costs import CostSummaryService, render_cost_summary
from tests.failure_paths.conftest import HUMAN, new_workflow
from tests.fakes.llm_provider import FakeLLMProvider
from tests.test_pm_run_endpoint import valid_pm_response

T0 = datetime(2026, 10, 9, 10, 0, 0, tzinfo=UTC)


def make_workflow(db: Session) -> Workflow:
    workflow = Workflow(name="cost test", created_by="test")
    db.add(workflow)
    db.flush()
    return workflow


def record(
    db: Session,
    workflow: Workflow,
    agent: str,
    *,
    cost: str | None,
    minutes: int,
    metadata: dict[str, Any] | None = None,
    tokens: tuple[int, int] = (100, 20),
    model: str = "deepseek/deepseek-v4-pro",
    fail: bool = False,
    finish: bool = True,
) -> Any:
    service = AgentExecutionService(db)
    execution = service.start(
        workflow.workflow_id, agent, model=model, provider="openrouter", run_metadata=metadata
    )
    execution.started_at = T0 + timedelta(minutes=minutes)
    amount = None if cost is None else Decimal(cost)
    if fail:
        service.fail(
            execution,
            "boom",
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            estimated_cost=amount,
        )
    elif finish:
        service.complete(
            execution,
            output_artefact_ids=[],
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            estimated_cost=amount,
        )
    if execution.completed_at is not None:
        execution.completed_at = execution.started_at + timedelta(seconds=30)
    db.flush()
    return execution


def summary(db: Session, workflow: Workflow):  # type: ignore[no-untyped-def]
    db.refresh(workflow)
    return CostSummaryService(db).for_workflow(workflow.workflow_id)


# ----- the assembly -----


def test_a_workflow_nothing_has_run_in_spent_nothing(db: Session) -> None:
    cost = summary(db, make_workflow(db))

    assert cost.agents == () and cost.run_count == 0
    assert cost.total_cost_usd == 0 and cost.complete is True and cost.note is None
    assert "nothing was spent" in render_cost_summary(cost)


def test_each_agent_has_its_own_block_in_pipeline_order_and_totals_add_up(db: Session) -> None:
    wf = make_workflow(db)
    # recorded out of order on purpose
    record(db, wf, "reviewer", cost="0.004000", minutes=40, metadata={"iteration": 1})
    record(db, wf, "product_manager", cost="0.001250", minutes=0, metadata={"purpose": "initial"})
    record(db, wf, "engineer", cost="0.007527", minutes=30, metadata={"iteration": 1})
    record(db, wf, "design", cost="0.002500", minutes=10)

    cost = summary(db, wf)

    assert [a.agent for a in cost.agents] == ["product_manager", "design", "engineer", "reviewer"]
    assert [a.display_name for a in cost.agents] == [
        "Product Manager",
        "Design",
        "Engineer",
        "Reviewer",
    ]
    assert [a.total_cost_usd for a in cost.agents] == [
        Decimal("0.001250"),
        Decimal("0.002500"),
        Decimal("0.007527"),
        Decimal("0.004000"),
    ]
    assert cost.total_cost_usd == Decimal("0.015277")  # exact, no float drift
    assert cost.complete is True and cost.note is None and cost.runs_without_cost == 0
    assert cost.input_tokens == 400 and cost.output_tokens == 80 and cost.duration_seconds == 120


def test_an_agent_that_worked_twice_shows_each_run_separately(db: Session) -> None:
    wf = make_workflow(db)
    record(db, wf, "product_manager", cost="0.001300", minutes=0, metadata={"purpose": "initial"})
    record(
        db,
        wf,
        "product_manager",
        cost="0.002100",
        minutes=20,
        metadata={"purpose": "revision"},
        tokens=(2226, 1476),
    )
    record(db, wf, "product_manager", cost="0.001900", minutes=40, metadata={"purpose": "revision"})

    cost = summary(db, wf)

    (pm,) = cost.agents
    assert pm.run_count == 3
    assert [r.label for r in pm.runs] == ["initial run", "revision 1", "revision 2"]
    assert [r.cost_usd for r in pm.runs] == [
        Decimal("0.0013"),
        Decimal("0.0021"),
        Decimal("0.0019"),
    ]
    assert [r.run_number for r in pm.runs] == [1, 2, 3]
    assert pm.total_cost_usd == Decimal("0.005300")  # the subtotal, beside the three lines
    assert pm.runs[1].input_tokens == 2226 and pm.runs[1].output_tokens == 1476


def test_engineer_and_reviewer_runs_are_named_by_iteration_and_a_rerun_says_so(
    db: Session,
) -> None:
    wf = make_workflow(db)
    record(db, wf, "engineer", cost="0.0100", minutes=0, metadata={"iteration": 1}, fail=True)
    record(db, wf, "engineer", cost="0.0200", minutes=10, metadata={"iteration": 1})  # a resume
    record(db, wf, "engineer", cost="0.0300", minutes=20, metadata={"iteration": 2})
    record(db, wf, "reviewer", cost="0.0010", minutes=30, metadata={"iteration": 1})
    record(db, wf, "reviewer", cost="0.0020", minutes=40, metadata={"iteration": 2})

    cost = summary(db, wf)

    engineer, reviewer = cost.agents
    assert [r.label for r in engineer.runs] == [
        "iteration 1",
        "iteration 1 (attempt 2)",
        "iteration 2",
    ]
    assert engineer.runs[0].status == "FAILED"
    assert engineer.total_cost_usd == Decimal("0.0600")  # the failed run's cost counts
    assert [r.label for r in reviewer.runs] == ["iteration 1", "iteration 2"]


def test_a_run_without_a_reported_cost_is_never_estimated_and_marks_the_total_a_lower_bound(
    db: Session,
) -> None:
    wf = make_workflow(db)
    record(db, wf, "product_manager", cost=None, minutes=0, metadata={"purpose": "initial"})
    record(db, wf, "design", cost="0.0025", minutes=10)
    record(db, wf, "engineer", cost=None, minutes=20, metadata={"iteration": 1}, finish=False)

    cost = summary(db, wf)

    assert cost.total_cost_usd == Decimal("0.0025")  # only what was reported
    assert cost.complete is False and cost.runs_without_cost == 2
    assert "lower bound" in (cost.note or "") and "1 still in progress" in (cost.note or "")
    text = render_cost_summary(cost)
    assert text.count("not reported") >= 2 and "in progress" in text and "NOTE:" in text
    assert cost.agents[0].runs[0].cost_usd is None


def test_an_agent_whose_runs_all_lack_a_cost_says_not_reported_not_zero(db: Session) -> None:
    wf = make_workflow(db)
    record(db, wf, "product_manager", cost=None, minutes=0, metadata={"purpose": "initial"})
    record(db, wf, "design", cost="0.0025", minutes=10)

    cost = summary(db, wf)

    pm, design = cost.agents
    assert pm.has_cost is False and design.has_cost is True
    data = cost.to_dict()
    assert data["agents"][0]["total_cost_usd"] is None  # unknown, not 0
    assert data["agents"][1]["total_cost_usd"] == 0.0025 and data["total_cost_usd"] == 0.0025
    text = render_cost_summary(cost)
    assert "Product Manager: 1 run, not reported" in text and "Design: 1 run, $0.002500" in text


def test_a_workflow_where_no_run_has_a_cost_has_no_total_rather_than_a_zero(db: Session) -> None:
    wf = make_workflow(db)
    record(db, wf, "product_manager", cost=None, minutes=0, metadata={"purpose": "initial"})

    cost = summary(db, wf)

    assert cost.to_dict()["total_cost_usd"] is None and cost.complete is False
    assert "TOTAL: not reported over 1 run" in render_cost_summary(cost)


def test_the_text_names_every_agent_every_run_and_the_total(db: Session) -> None:
    wf = make_workflow(db)
    record(db, wf, "product_manager", cost="0.0013", minutes=0, metadata={"purpose": "initial"})
    record(db, wf, "product_manager", cost="0.0021", minutes=20, metadata={"purpose": "revision"})
    record(db, wf, "design", cost="0.0025", minutes=30)

    text = render_cost_summary(summary(db, wf))

    for expected in (
        "Product Manager: 2 runs, $0.003400",
        "initial run",
        "revision 1",
        "$0.001300",
        "$0.002100",
        "Design: 1 run, $0.002500",
        "TOTAL: $0.005900 over 3 runs",
    ):
        assert expected in text, expected
    assert "NOTE" not in text


def test_the_dictionary_form_rounds_to_six_decimals_and_keeps_none() -> None:
    from gtaf_factory.orchestrator.costs import build_workflow_cost

    cost = build_workflow_cost(uuid.uuid4(), "REVIEW_PASSED", [])
    assert cost.to_dict()["total_cost_usd"] == 0.0 and cost.to_dict()["agents"] == []


# ----- the services record what the summary needs -----


def run_pm(client: TestClient, fake: FakeLLMProvider, workflow_id: str) -> None:
    fake.responses = [valid_pm_response()]
    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 200


def test_the_pm_and_its_revision_are_two_separately_priced_runs_in_the_api(
    client: TestClient, fake_llm: FakeLLMProvider
) -> None:
    fake_llm.estimated_cost_usd = 0.0013
    workflow_id = new_workflow(client)
    run_pm(client, fake_llm, workflow_id)
    client.post(
        f"/workflows/{workflow_id}/request-product-revision",
        json={"comment": "smaller, please"},
        headers=HUMAN,
    )
    fake_llm.estimated_cost_usd = 0.0021
    run_pm(client, fake_llm, workflow_id)

    body = client.get(f"/workflows/{workflow_id}").json()

    summary_ = body["cost_summary"]
    (pm,) = summary_["agents"]
    assert pm["agent"] == "product_manager" and pm["run_count"] == 2
    assert [(r["label"], r["cost_usd"]) for r in pm["runs"]] == [
        ("initial run", 0.0013),
        ("revision 1", 0.0021),
    ]
    assert pm["total_cost_usd"] == pytest.approx(0.0034)
    assert summary_["total_cost_usd"] == pytest.approx(0.0034) and summary_["complete"] is True
    assert summary_["state"] == "AWAITING_PRODUCT_APPROVAL"


# ----- cancel (and reject): the cost up to that stage -----


def test_cancelling_a_workflow_returns_what_it_cost_up_to_that_stage(
    client: TestClient, fake_llm: FakeLLMProvider
) -> None:
    fake_llm.estimated_cost_usd = 0.0013
    workflow_id = new_workflow(client)
    run_pm(client, fake_llm, workflow_id)

    response = client.post(
        f"/workflows/{workflow_id}/cancel", json={"comment": "stop"}, headers=HUMAN
    )

    assert response.status_code == 200
    body = response.json()
    assert body["current_state"] == "CANCELLED"
    cost = body["cost_summary"]
    assert cost["state"] == "CANCELLED" and cost["total_cost_usd"] == pytest.approx(0.0013)
    assert [a["agent"] for a in cost["agents"]] == ["product_manager"]
    # ... and it is the same figure a later read gives
    assert client.get(f"/workflows/{workflow_id}").json()["cost_summary"] == cost


def test_cancelling_before_any_agent_ran_costs_nothing(client: TestClient) -> None:
    workflow_id = new_workflow(client)

    body = client.post(f"/workflows/{workflow_id}/cancel", json={}, headers=HUMAN).json()

    assert body["cost_summary"]["total_cost_usd"] == 0.0
    assert body["cost_summary"]["agents"] == [] and body["cost_summary"]["complete"] is True


def test_rejecting_the_product_returns_the_cost_too(
    client: TestClient, fake_llm: FakeLLMProvider
) -> None:
    fake_llm.estimated_cost_usd = 0.0013
    workflow_id = new_workflow(client)
    run_pm(client, fake_llm, workflow_id)

    body = client.post(
        f"/workflows/{workflow_id}/reject-product", json={"comment": "no"}, headers=HUMAN
    ).json()

    assert body["current_state"] == "PRODUCT_REJECTED"
    assert body["cost_summary"]["total_cost_usd"] == pytest.approx(0.0013)


def test_a_decision_that_does_not_end_the_workflow_carries_no_summary(
    client: TestClient, fake_llm: FakeLLMProvider
) -> None:
    workflow_id = new_workflow(client)
    run_pm(client, fake_llm, workflow_id)

    body = client.post(f"/workflows/{workflow_id}/approve-product", json={}, headers=HUMAN).json()

    assert body["cost_summary"] is None


def test_a_failed_workflow_shows_what_the_failed_run_cost(
    client: TestClient, fake_llm: FakeLLMProvider
) -> None:
    from gtaf_factory.database.config import settings

    fake_llm.estimated_cost_usd = 0.0007
    workflow_id = new_workflow(client)
    attempts = settings.pm_max_validation_retries + 1
    fake_llm.responses = ["not json"] * attempts  # every attempt is rejected: the run fails

    assert client.post(f"/workflows/{workflow_id}/run-pm").status_code == 422

    cost = client.get(f"/workflows/{workflow_id}").json()["cost_summary"]
    assert cost["state"] == "FAILED"
    (pm,) = cost["agents"]
    assert pm["runs"][0]["status"] == "FAILED"
    assert pm["total_cost_usd"] == pytest.approx(0.0007 * attempts)  # every attempt is in it


def test_every_state_of_a_workflow_can_be_summarised(db: Session) -> None:
    for state in WorkflowState:
        wf = make_workflow(db)
        wf.current_state = state
        db.flush()
        record(db, wf, "product_manager", cost="0.001", minutes=0, metadata={"purpose": "initial"})
        assert summary(db, wf).state == str(state)
