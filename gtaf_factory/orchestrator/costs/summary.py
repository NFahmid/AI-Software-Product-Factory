"""Cost summary of one workflow: what every agent run spent, run by run, up to the stage reached.

The data is what each agent already records on its ``AgentExecution`` row (model, provider, tokens,
estimated cost, duration, status), so the summary is available in any state: at the end of a
finished workflow, after a failure, or after a cancellation (it then covers the work done until
that stage).

* Every run of an agent is its own line. An agent that works more than once (the PM after a
  revision, the Engineer and the Reviewer once per iteration, a resumed run) shows each run
  separately, labelled from what the run recorded when it started.
* A cost is only ever what the provider reported. A run without one (an older run, a provider that
  sent none, a run still in progress) is shown as such and never estimated; the workflow total is
  then marked incomplete: it is the sum of the reported costs, a lower bound.
* The tokens and cost of a run include every attempt of that run, failed ones too.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.agent_execution import AgentExecution, AgentExecutionStatus
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.schemas.visual_review import MOCKUP_PURPOSE

#: The agents whose output a person can send back (each such run is "revision n").
REVISED_AGENTS = ("product_manager", "design")
#: Pipeline order of the agents; any other agent type follows, alphabetically.
AGENT_ORDER = (
    "attachment_describe",
    "repo_profile",
    "product_manager",
    "investigator",
    "design",
    "engineer",
    "reviewer",
)
DISPLAY_NAMES = {
    "attachment_describe": "Attachment Description",
    "repo_profile": "Repo Profile",
    "product_manager": "Product Manager",
    "investigator": "Investigator",
    "design": "Design",
    "engineer": "Engineer",
    "reviewer": "Reviewer",
}
_MICRO = Decimal("0.000001")


@dataclass(frozen=True, slots=True)
class RunCost:
    execution_id: uuid.UUID
    run_number: int  # the n-th run of this agent in the workflow
    label: str  # "initial run", "revision 1", "iteration 2", "run 3", ...
    model: str | None
    provider: str | None
    status: str
    started_at: datetime
    duration_seconds: float | None
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: Decimal | None  # None: not reported (never estimated)
    retries: int

    @property
    def in_progress(self) -> bool:
        return self.status == AgentExecutionStatus.RUNNING.value


@dataclass(frozen=True, slots=True)
class AgentCost:
    agent: str
    display_name: str
    runs: tuple[RunCost, ...]

    @property
    def run_count(self) -> int:
        return len(self.runs)

    @property
    def total_cost_usd(self) -> Decimal:
        return sum((r.cost_usd for r in self.runs if r.cost_usd is not None), Decimal(0))

    @property
    def input_tokens(self) -> int:
        return sum(r.input_tokens or 0 for r in self.runs)

    @property
    def output_tokens(self) -> int:
        return sum(r.output_tokens or 0 for r in self.runs)

    @property
    def duration_seconds(self) -> float:
        return sum(r.duration_seconds or 0.0 for r in self.runs)

    @property
    def runs_without_cost(self) -> int:
        return sum(1 for r in self.runs if r.cost_usd is None)

    @property
    def has_cost(self) -> bool:
        """At least one run has a reported cost (otherwise the subtotal is "not reported")."""
        return any(r.cost_usd is not None for r in self.runs)


@dataclass(frozen=True, slots=True)
class WorkflowCost:
    workflow_id: uuid.UUID
    state: str  # the stage the figures run up to
    agents: tuple[AgentCost, ...] = field(default_factory=tuple)

    @property
    def runs(self) -> tuple[RunCost, ...]:
        return tuple(r for a in self.agents for r in a.runs)

    @property
    def run_count(self) -> int:
        return len(self.runs)

    @property
    def total_cost_usd(self) -> Decimal:
        return sum((a.total_cost_usd for a in self.agents), Decimal(0))

    @property
    def input_tokens(self) -> int:
        return sum(a.input_tokens for a in self.agents)

    @property
    def output_tokens(self) -> int:
        return sum(a.output_tokens for a in self.agents)

    @property
    def duration_seconds(self) -> float:
        return sum(a.duration_seconds for a in self.agents)

    @property
    def runs_without_cost(self) -> int:
        return sum(a.runs_without_cost for a in self.agents)

    @property
    def has_cost(self) -> bool:
        """Nothing has run (so nothing was spent), or at least one run has a reported cost."""
        return not self.runs or any(a.has_cost for a in self.agents)

    @property
    def complete(self) -> bool:
        """Every run has a reported cost and none is still running."""
        return self.runs_without_cost == 0

    @property
    def note(self) -> str | None:
        if self.complete:
            return None
        missing = self.runs_without_cost
        running = sum(1 for r in self.runs if r.in_progress)
        parts = [
            f"{missing} run{'s' if missing != 1 else ''} without a reported cost "
            "(never estimated): the total is a lower bound"
        ]
        if running:
            parts.append(f"{running} still in progress")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        """JSON-friendly form (costs as floats rounded to 6 decimals)."""

        def money(value: Decimal | None) -> float | None:
            return None if value is None else float(value.quantize(_MICRO))

        return {
            "workflow_id": str(self.workflow_id),
            "state": self.state,
            "total_cost_usd": money(self.total_cost_usd) if self.has_cost else None,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "duration_seconds": round(self.duration_seconds, 1),
            "run_count": self.run_count,
            "runs_without_cost": self.runs_without_cost,
            "complete": self.complete,
            "note": self.note,
            "agents": [
                {
                    "agent": a.agent,
                    "display_name": a.display_name,
                    "run_count": a.run_count,
                    "total_cost_usd": money(a.total_cost_usd) if a.has_cost else None,
                    "input_tokens": a.input_tokens,
                    "output_tokens": a.output_tokens,
                    "duration_seconds": round(a.duration_seconds, 1),
                    "runs_without_cost": a.runs_without_cost,
                    "runs": [
                        {
                            "execution_id": str(r.execution_id),
                            "run_number": r.run_number,
                            "label": r.label,
                            "model": r.model,
                            "provider": r.provider,
                            "status": r.status,
                            "started_at": r.started_at.isoformat(),
                            "duration_seconds": (
                                None if r.duration_seconds is None else round(r.duration_seconds, 1)
                            ),
                            "input_tokens": r.input_tokens,
                            "output_tokens": r.output_tokens,
                            "cost_usd": money(r.cost_usd),
                            "retries": r.retries,
                        }
                        for r in a.runs
                    ],
                }
                for a in self.agents
            ],
        }


def _agent_sort_key(agent: str) -> tuple[int, str]:
    return (AGENT_ORDER.index(agent), "") if agent in AGENT_ORDER else (len(AGENT_ORDER), agent)


def _base_label(agent: str, metadata: dict[str, Any], number: int, revisions_so_far: int) -> str:
    purpose = metadata.get("purpose")
    iteration = metadata.get("iteration")
    if agent == "attachment_describe" and isinstance(metadata.get("filename"), str):
        return metadata["filename"]
    if agent == "repo_profile" and purpose == "profile":
        return "profile generation"
    if agent == "product_manager" and purpose == "initial":
        return "initial run"
    if agent in REVISED_AGENTS and purpose == "revision":
        return f"revision {revisions_so_far + 1}"
    if purpose == MOCKUP_PURPOSE and isinstance(iteration, int):
        return f"mockup comparison, iteration {iteration}"
    if isinstance(iteration, int):
        return f"iteration {iteration}"
    return f"run {number}"


def build_workflow_cost(
    workflow_id: uuid.UUID, state: str, executions: list[AgentExecution]
) -> WorkflowCost:
    """Assemble the summary from execution rows (any order)."""
    by_agent: dict[str, list[AgentExecution]] = {}
    for row in sorted(executions, key=lambda e: e.started_at):
        by_agent.setdefault(row.agent_type, []).append(row)

    agents = []
    for agent in sorted(by_agent, key=_agent_sort_key):
        runs: list[RunCost] = []
        seen_labels: dict[str, int] = {}
        revisions = 0
        for number, row in enumerate(by_agent[agent], start=1):
            metadata = row.run_metadata or {}
            label = _base_label(agent, metadata, number, revisions)
            if agent in REVISED_AGENTS and metadata.get("purpose") == "revision":
                revisions += 1
            seen_labels[label] = seen_labels.get(label, 0) + 1
            if seen_labels[label] > 1:  # the same iteration run again (a resume, a re-run)
                label = f"{label} (attempt {seen_labels[label]})"
            duration = (
                (row.completed_at - row.started_at).total_seconds() if row.completed_at else None
            )
            runs.append(
                RunCost(
                    execution_id=row.execution_id,
                    run_number=number,
                    label=label,
                    model=row.model,
                    provider=row.provider,
                    status=str(row.status.value),
                    started_at=row.started_at,
                    duration_seconds=duration,
                    input_tokens=row.input_tokens,
                    output_tokens=row.output_tokens,
                    cost_usd=None if row.estimated_cost is None else Decimal(row.estimated_cost),
                    retries=row.retry_count or 0,
                )
            )
        agents.append(
            AgentCost(
                agent=agent,
                display_name=DISPLAY_NAMES.get(agent, agent.replace("_", " ").title()),
                runs=tuple(runs),
            )
        )
    return WorkflowCost(workflow_id=workflow_id, state=state, agents=tuple(agents))


class CostSummaryService:
    """Reads the execution rows of a workflow and assembles its cost summary. Read-only."""

    def __init__(self, db: Session) -> None:
        self._db = db

    def for_workflow(self, workflow_id: uuid.UUID) -> WorkflowCost:
        workflow = self._db.get(Workflow, workflow_id)
        state = str(workflow.current_state) if workflow is not None else "UNKNOWN"
        rows = list(
            self._db.scalars(
                select(AgentExecution)
                .where(AgentExecution.workflow_id == workflow_id)
                .order_by(AgentExecution.started_at)
            )
        )
        return build_workflow_cost(workflow_id, state, rows)


# ----- text form -----


def _usd(value: Decimal | None, known: bool = True) -> str:
    return "not reported" if value is None or not known else f"${value.quantize(_MICRO)}"


def _secs(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}s"


def render_cost_summary(cost: WorkflowCost) -> str:
    """The summary as text: each agent with its runs, then the workflow total."""
    lines = [f"Cost summary (workflow {cost.workflow_id}, up to state {cost.state})"]
    if not cost.agents:
        lines.append("  no agent has run yet: nothing was spent")
    for agent in cost.agents:
        plural = "s" if agent.run_count != 1 else ""
        lines.append(
            f"  {agent.display_name}: {agent.run_count} run{plural}, "
            f"{_usd(agent.total_cost_usd, agent.has_cost)}"
            f"  (tokens in {agent.input_tokens:,} / out {agent.output_tokens:,},"
            f" {_secs(agent.duration_seconds)})"
        )
        for run in agent.runs:
            status = "in progress" if run.in_progress else run.status.lower()
            lines.append(
                f"    - {run.label} [{status}]  {run.model or '-'}"
                f"  in {run.input_tokens if run.input_tokens is not None else '-'}"
                f" / out {run.output_tokens if run.output_tokens is not None else '-'}"
                f"  {_secs(run.duration_seconds)}"
                + (
                    f"  {run.retries} retr{'ies' if run.retries != 1 else 'y'}"
                    if run.retries
                    else ""
                )
                + f"  {_usd(run.cost_usd)}"
            )
    lines.append(
        f"  TOTAL: {_usd(cost.total_cost_usd, cost.has_cost)} over {cost.run_count} run"
        f"{'s' if cost.run_count != 1 else ''}"
        f"  (tokens in {cost.input_tokens:,} / out {cost.output_tokens:,},"
        f" {_secs(cost.duration_seconds)})"
    )
    if cost.note:
        lines.append(f"  NOTE: {cost.note}")
    return "\n".join(lines)
