"""Describing the images of a request before its workflow exists, and recording what that cost.

The person reads (and may rewrite) a description before any agent works from it, so this runs at
intake. The workflow the cost belongs to is only made afterwards: each run is kept in memory and
written with the workflow (``record_runs``). When the person gives up first, nothing is written.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from gtaf_factory.agents.attachment_describe.agent import AGENT_TYPE, AttachmentDescribeAgent
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.integrations.llm.types import LLMResponse
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.attachments.intake import PreparedAttachment

PURPOSE = "attachment_description"


@dataclass(frozen=True)
class DescriptionRun:
    """One attempt to describe one image: the text, or why there is none, and what it used."""

    filename: str
    model: str
    prompt_version: str | None
    started_at: datetime
    completed_at: datetime
    text: str | None
    error: str | None
    input_tokens: int | None = None
    output_tokens: int | None = None
    #: None: no call reported a cost.
    cost_usd: Decimal | None = None


def clean_notes(text: str) -> str:
    """A description as it may be stored: no control characters, secret shaped strings masked."""
    kept = "".join(ch for ch in text if ch in "\n\t" or not (ord(ch) < 32 or 127 <= ord(ch) < 160))
    return scrub(kept).strip()


class AttachmentDescriber:
    def __init__(
        self,
        agent: AttachmentDescribeAgent,
        *,
        model: str,
        max_chars: int,
        provider: str = "openrouter",
    ) -> None:
        self._agent = agent
        self.model = model
        self.max_chars = max_chars
        self.provider = provider

    def describe(self, attachment: PreparedAttachment) -> DescriptionRun:
        """Never raises for a failed call: the run says what went wrong (Ctrl+C does pass)."""
        started = datetime.now(UTC)
        responses: list[LLMResponse] = []
        text: str | None = None
        error: str | None = None
        version: str | None = None
        try:
            output = self._agent.describe(
                attachment.content,
                attachment.media_type,
                attachment.purpose.value,
                max_chars=self.max_chars,
                responses=responses,
            )
        except Exception as exc:  # noqa: BLE001 - the person chooses what happens next
            error = f"{type(exc).__name__}: {exc}"
        else:
            version = output.prompt_version
            error = output.error
            if output.text is not None:
                text = clean_notes(output.text) or None
                error = None if text else "the description was empty"
        usages = [r.usage for r in responses if r.usage is not None]
        costs = [r.estimated_cost_usd for r in responses if r.estimated_cost_usd is not None]
        return DescriptionRun(
            filename=attachment.filename,
            model=self.model,
            prompt_version=version,
            started_at=started,
            completed_at=datetime.now(UTC),
            text=text,
            error=None if error is None else scrub(error)[:500],
            input_tokens=sum(u.input_tokens or 0 for u in usages) or None,
            output_tokens=sum(u.output_tokens or 0 for u in usages) or None,
            cost_usd=Decimal(str(sum(costs))) if costs else None,
        )


def record_runs(
    db: Session,
    workflow_id: uuid.UUID,
    runs: Sequence[DescriptionRun],
    *,
    provider: str = "openrouter",
) -> None:
    """Write the description runs of a new workflow as agent runs, failed ones included, so that
    the cost report shows them. Flush only: the caller commits."""
    executions = AgentExecutionService(db)
    for run in runs:
        execution = executions.start(
            workflow_id,
            AGENT_TYPE,
            model=run.model,
            provider=provider,
            run_metadata={
                "purpose": PURPOSE,
                "filename": run.filename,
                "prompt_version": run.prompt_version,
            },
        )
        if run.text is None:
            executions.fail(
                execution,
                run.error or "no valid answer",
                input_tokens=run.input_tokens,
                output_tokens=run.output_tokens,
                estimated_cost=run.cost_usd,
            )
        else:
            executions.complete(
                execution,
                input_tokens=run.input_tokens,
                output_tokens=run.output_tokens,
                estimated_cost=run.cost_usd,
            )
        # The call happened at intake, before there was a workflow to record it under.
        execution.started_at, execution.completed_at = run.started_at, run.completed_at
    db.flush()


__all__ = ["PURPOSE", "AttachmentDescriber", "DescriptionRun", "clean_notes", "record_runs"]
