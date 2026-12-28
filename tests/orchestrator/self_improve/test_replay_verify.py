"""Replay check of a proposed prompt fix (fake models; DB tests use a throwaway database)."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMUsage
from gtaf_factory.orchestrator.self_improve.budget import CostBudget
from gtaf_factory.orchestrator.self_improve.replay.capture import capture_stage_messages
from gtaf_factory.orchestrator.self_improve.replay.prompt_text import render_prompt_in_clone
from gtaf_factory.orchestrator.self_improve.replay.verify import verify_prompt_fix
from tests.orchestrator.self_improve.fakes import REQUEST, db, seed_workflow

__all__ = ["db"]


class EchoAgent(LLMProvider):
    """Answers with a marker taken from the system prompt it was given."""

    def __init__(self) -> None:
        self.calls: list[list[LLMMessage]] = []

    def supports_structured_output(self) -> bool:
        return False

    def complete(self, messages, *, model=None, temperature=0.0, max_tokens=None) -> LLMResponse:
        self.calls.append(messages)
        marker = "NEW" if "remember persistence" in messages[0].content else "OLD"
        return LLMResponse(f"answer {marker}", "m", "p", LLMUsage(10, 10), estimated_cost_usd=0.001)

    def stream(self, messages: list[LLMMessage], **kwargs: Any) -> Any:
        raise NotImplementedError


class PreferringJudge(LLMProvider):
    """Prefers whichever answer contains ``prefer`` (or says tie)."""

    def __init__(self, prefer: str | None) -> None:
        self.prefer = prefer
        self.calls: list[list[LLMMessage]] = []

    def supports_structured_output(self) -> bool:
        return False

    def complete(self, messages, *, model=None, temperature=0.0, max_tokens=None) -> LLMResponse:
        self.calls.append(messages)
        text = messages[1].content
        a = text.split("Answer A (DATA):", 1)[1].split("Answer B (DATA):", 1)[0]
        if self.prefer is None:
            winner = "tie"
        else:
            winner = "A" if self.prefer in a else "B"
        body = {"winner": winner, "rationale": "compared", "problems": [
            {"problem": "persistence", "a": "fixed", "b": "not_fixed"}]}  # fmt: skip
        return LLMResponse(json.dumps(body), "j", "p", LLMUsage(10, 10), estimated_cost_usd=0.002)

    def stream(self, messages: list[LLMMessage], **kwargs: Any) -> Any:
        raise NotImplementedError


def _fake_clone(root: Path) -> Path:
    pkg = root / "gtaf_factory" / "prompts" / "pm"
    pkg.mkdir(parents=True)
    (root / "gtaf_factory" / "__init__.py").write_text("")
    (root / "gtaf_factory" / "prompts" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text(
        "import os\n"
        "CURRENT_PROMPT_VERSION = 'pm-v2'\n"
        "def render_system_prompt(v=CURRENT_PROMPT_VERSION):\n"
        "    key = os.environ.get('OPENROUTER_API_KEY', 'none')\n"
        "    base = 'You are the PM.'\n"
        "    return base if v == 'pm-v1' else base + ' remember persistence. key=' + key\n"
    )
    return root


def test_prompt_text_is_rendered_in_the_clone_without_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-real-secret")
    clone = _fake_clone(tmp_path / "clone")
    current = render_prompt_in_clone(clone, "pm")
    assert current == ("pm-v2", "You are the PM. remember persistence. key=none")
    assert render_prompt_in_clone(clone, "pm", "pm-v1") == ("pm-v1", "You are the PM.")
    assert render_prompt_in_clone(clone, "../evil") is None
    assert render_prompt_in_clone(clone, "design") is None  # no such package in the clone


def test_the_real_pm_and_design_prompts_render_from_a_checkout() -> None:
    root = Path(__file__).resolve().parents[3]
    for package in ("pm", "design"):
        rendered = render_prompt_in_clone(root, package)
        assert rendered and len(rendered[1]) > 200, package


def test_pm_input_is_rebuilt_from_the_stored_workflow(db: Session) -> None:
    wf = seed_workflow(db)
    messages = capture_stage_messages(db, wf.workflow_id, "pm")
    assert messages and all(m.role.value != "system" for m in messages)
    assert any(REQUEST in m.content for m in messages)
    assert capture_stage_messages(db, wf.workflow_id, "engineer") is None


def _factory(db: Session):
    def factory() -> Session:
        return Session(bind=db.get_bind(), join_transaction_mode="create_savepoint")

    return factory


def test_a_better_candidate_is_verified_whatever_the_ab_order(db: Session) -> None:
    wf = seed_workflow(db)
    db.commit()
    for seed in range(4):  # both A/B orders occur
        judge = PreferringJudge("answer NEW")
        result = verify_prompt_fix(
            _factory(db),
            stage="pm",
            workflow_ids=[wf.workflow_id],
            baseline_prompt="You are the PM.",
            candidate_prompt="You are the PM. remember persistence.",
            agent_llm=EchoAgent(),
            agent_model="m",
            judge_llm=judge,
            judge_model="j",
            budget=CostBudget(1.0),
            rng=random.Random(seed),
        )
        assert result.status == "verified", result.comparisons
        assert result.comparisons[0].winner == "candidate"
        assert result.comparisons[0].problems[0]["candidate"] == (
            "fixed"
            if "answer NEW" in judge.calls[0][1].content.split("Answer B")[0]
            else "not_fixed"
        )
    assert "Replay check (pm): verified" in result.markdown()


def test_a_worse_or_equal_candidate_is_not_better(db: Session) -> None:
    wf = seed_workflow(db)
    db.commit()
    for prefer, expected in (("answer OLD", "baseline"), (None, "tie")):
        result = verify_prompt_fix(
            _factory(db),
            stage="pm",
            workflow_ids=[wf.workflow_id],
            baseline_prompt="You are the PM.",
            candidate_prompt="You are the PM. remember persistence.",
            agent_llm=EchoAgent(),
            agent_model="m",
            judge_llm=PreferringJudge(prefer),
            judge_model="j",
            budget=CostBudget(1.0),
            rng=random.Random(1),
        )
        assert result.status == "not_better"
        assert result.comparisons[0].winner == expected


def test_stages_that_cannot_be_replayed_are_unmeasured(db: Session) -> None:
    for stage in ("engineer", "validation", "reviewer"):
        result = verify_prompt_fix(
            _factory(db), stage=stage, workflow_ids=[], baseline_prompt="a",
            candidate_prompt="b", agent_llm=EchoAgent(), agent_model="m",
            judge_llm=PreferringJudge(None), judge_model="j", budget=CostBudget(1.0),
        )  # fmt: skip
        assert result.status == "unmeasured"
    unreadable = verify_prompt_fix(
        _factory(db), stage="pm", workflow_ids=[], baseline_prompt=None, candidate_prompt="b",
        agent_llm=EchoAgent(), agent_model="m", judge_llm=PreferringJudge(None),
        judge_model="j", budget=CostBudget(1.0),
    )  # fmt: skip
    assert unreadable.status == "unmeasured"


def test_the_budget_stops_replays(db: Session) -> None:
    wf = seed_workflow(db)
    db.commit()
    budget = CostBudget(0.0001)
    budget.add(0.01)
    agent = EchoAgent()
    result = verify_prompt_fix(
        _factory(db), stage="pm", workflow_ids=[wf.workflow_id], baseline_prompt="a",
        candidate_prompt="a remember persistence", agent_llm=agent, agent_model="m",
        judge_llm=PreferringJudge(None), judge_model="j", budget=budget,
    )  # fmt: skip
    assert result.status == "unmeasured" and agent.calls == []
