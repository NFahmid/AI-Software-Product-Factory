"""Check that a proposed prompt fix helps, before any factory merge request is opened.

For each workflow that triggered the proposal (1-3), the blamed stage's agent is replayed on the
exact messages it sent (``capture.py``): once behind the current system prompt and once behind the
candidate's. A fix judge compares the two answers blind (A/B order is random) against the user's
request and the problems the evaluation found. The fix is "verified" when the candidate wins at
least one workflow and loses none; otherwise it is "not_better". Stages that cannot be replayed
(engineer, validation, reviewer, repo_profile, investigation) and non-prompt fixes are
"unmeasured". Nothing here writes to the database or touches a repository.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMRole
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve.budget import CostBudget
from gtaf_factory.orchestrator.self_improve.replay.capture import (
    REPLAYABLE_STAGES,
    capture_stage_messages,
)
from gtaf_factory.prompts.fix_judge import render_system_prompt, render_user_prompt

VerificationStatus = Literal["verified", "not_better", "unmeasured"]
Winner = Literal["candidate", "baseline", "tie", "error"]
MAX_WORKFLOWS = 3


@dataclass
class ReplayComparison:
    workflow_id: uuid.UUID
    winner: Winner
    rationale: str = ""
    problems: list[dict[str, str]] = field(default_factory=list)
    error: str = ""


@dataclass
class FixVerification:
    status: VerificationStatus
    stage: str
    reason: str
    comparisons: list[ReplayComparison] = field(default_factory=list)
    cost_usd: float = 0.0

    @property
    def verified(self) -> bool:
        return self.status == "verified"

    def markdown(self) -> str:
        """A table for the merge request description."""
        lines = [
            f"**Replay check ({self.stage}): {self.status.replace('_', ' ')}.** {self.reason}",
        ]
        if self.comparisons:
            lines += ["", "| Workflow | Result | Why |", "|---|---|---|"]
            for c in self.comparisons:
                why = (c.error or c.rationale).replace("|", "/").replace("\n", " ")[:300]
                lines.append(f"| `{str(c.workflow_id)[:8]}` | {c.winner} | {why} |")
        return "\n".join(lines)


def problems_for(db: Session, workflow_id: uuid.UUID) -> tuple[str, list[str]]:
    """The raw request and the evaluation's problems (failed requirements + findings)."""
    from gtaf_factory.orchestrator.self_improve.evaluate import extract_raw_problem_statement

    rows = ArtefactService(db).get_for_workflow(workflow_id)
    evals = [a for a in rows if a.type is ArtefactType.EVALUATION_REPORT]
    problems: list[str] = []
    if evals:
        content = max(evals, key=lambda a: (a.created_at, a.version)).content
        for req in content.get("requirements") or []:
            if req.get("status") in {"fail", "partial"}:
                stage = req.get("stage_blame") or "?"
                problems.append(f"[{stage}] {req.get('status')}: {req.get('requirement')}")
        for finding in content.get("findings") or []:
            stage = finding.get("stage") or "?"
            problems.append(f"[{stage}] {finding.get('severity')}: {finding.get('summary')}")
    try:
        request = extract_raw_problem_statement(db, workflow_id)
    except Exception:  # noqa: BLE001
        request = ""
    return request, problems[:20]


def verify_prompt_fix(
    session_factory: Callable[[], Session],
    *,
    stage: str,
    workflow_ids: list[uuid.UUID],
    baseline_prompt: str | None,
    candidate_prompt: str | None,
    agent_llm: LLMProvider,
    agent_model: str,
    judge_llm: LLMProvider,
    judge_model: str,
    budget: CostBudget,
    rng: random.Random | None = None,
    progress: Callable[[str], None] = lambda _m: None,
) -> FixVerification:
    if stage not in REPLAYABLE_STAGES:
        return FixVerification(
            "unmeasured", stage, f"the {stage} stage cannot be replayed on stored inputs yet"
        )
    if not baseline_prompt or not candidate_prompt:
        return FixVerification(
            "unmeasured", stage, "the prompt text could not be read from the version files"
        )
    if baseline_prompt == candidate_prompt:
        return FixVerification("not_better", stage, "the candidate prompt is identical")
    rng = rng or random.Random()
    result = FixVerification("not_better", stage, "")
    spent_before = budget.spent_usd
    for workflow_id in workflow_ids[:MAX_WORKFLOWS]:
        with session_factory() as db:
            messages = capture_stage_messages(db, workflow_id, stage)
            request, problems = problems_for(db, workflow_id)
        if not messages:
            result.comparisons.append(
                ReplayComparison(
                    workflow_id, "error", error="the stored input could not be rebuilt"
                )
            )
            continue
        answers: dict[str, str] = {}
        try:
            for name, prompt in (("baseline", baseline_prompt), ("candidate", candidate_prompt)):
                budget.check(f"replaying the {stage} stage")
                progress(f"Replaying {stage} on {str(workflow_id)[:8]} with the {name} prompt...")
                response = agent_llm.complete(
                    [LLMMessage(LLMRole.SYSTEM, prompt), *messages], model=agent_model,
                    temperature=0.0,
                )  # fmt: skip
                budget.add(response.estimated_cost_usd)
                answers[name] = response.content
            candidate_is_a = rng.random() < 0.5
            a, b = (
                (answers["candidate"], answers["baseline"])
                if candidate_is_a
                else (answers["baseline"], answers["candidate"])
            )
            budget.check("judging the replay")
            judged = judge_llm.complete(
                [
                    LLMMessage(LLMRole.SYSTEM, render_system_prompt()),
                    LLMMessage(
                        LLMRole.USER,
                        render_user_prompt(
                            request=request, problems=problems, answer_a=a, answer_b=b
                        ),
                    ),
                ],
                model=judge_model,
                temperature=0.0,
            )
            budget.add(judged.estimated_cost_usd)
            parsed, _ = parse_model_json(judged.content)
            if not isinstance(parsed, dict):
                raise ValueError("the fix judge did not answer with an object")
            raw = str(parsed.get("winner") or "").strip().upper()
            winner: Winner = (
                "tie"
                if raw not in {"A", "B"}
                else ("candidate" if (raw == "A") == candidate_is_a else "baseline")
            )
            problems_out = []
            for p in parsed.get("problems") or []:
                if isinstance(p, dict):
                    cand, base = (
                        (p.get("a"), p.get("b")) if candidate_is_a else (p.get("b"), p.get("a"))
                    )
                    problems_out.append(
                        {"problem": str(p.get("problem", ""))[:200],
                         "candidate": str(cand), "baseline": str(base)}
                    )  # fmt: skip
            result.comparisons.append(
                ReplayComparison(
                    workflow_id, winner, str(parsed.get("rationale") or "")[:800], problems_out
                )
            )
        except Exception as exc:  # noqa: BLE001 - recorded per workflow; budget errors included
            result.comparisons.append(
                ReplayComparison(workflow_id, "error", error=f"{type(exc).__name__}: {exc}"[:300])
            )
            if type(exc).__name__ == "BudgetExceeded":
                break
    result.cost_usd = budget.spent_usd - spent_before
    wins = sum(1 for c in result.comparisons if c.winner == "candidate")
    losses = sum(1 for c in result.comparisons if c.winner == "baseline")
    judged_count = sum(1 for c in result.comparisons if c.winner != "error")
    if judged_count == 0:
        result.status = "unmeasured"
        result.reason = "no replay could be judged"
    elif wins >= 1 and losses == 0:
        result.status = "verified"
        result.reason = f"the changed prompt did better on {wins} of {judged_count} workflow(s)"
    else:
        result.status = "not_better"
        result.reason = (
            f"the changed prompt won {wins}, lost {losses}, tied "
            f"{judged_count - wins - losses} of {judged_count} replay(s)"
        )
    return result
