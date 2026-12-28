"""The optional "what changed" text per page (LC-43), written by a vision model.

Off unless the project's ``preview:`` section sets ``describe: true``, because it costs a model call
(or a few: four pages per call) per iteration. Every call is an ``agent_executions`` row of type
``visual_describe`` with its tokens and the cost the provider reported, so it shows up in the cost
report like any other agent. A text is data: it is stored in the screenshot manifest, scrubbed, and
drawn by the viewer with ``textContent``. A failure never fails the capture; the manifest just says
the description is unavailable.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.visual_review.describe import AGENT_TYPE, DescribedPair, VisualDescribeAgent
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.orchestrator.agent_executions.service import AgentExecutionService
from gtaf_factory.orchestrator.local_copies.shots.models import Description
from gtaf_factory.orchestrator.local_copies.shots.service import DescribePair


class VisionShotDescriber:
    def __init__(
        self,
        session: Callable[[], AbstractContextManager[Session]],
        agent: VisualDescribeAgent,
        *,
        model: str,
        provider: str = "openrouter",
    ) -> None:
        self._session = session
        self._agent = agent
        self._model = model
        self._provider = provider

    def describe(
        self, workflow_id: uuid.UUID, pairs: list[DescribePair], facts: dict[str, Any]
    ) -> tuple[list[Description], str | None]:
        described = [
            DescribedPair(p.route, p.viewport, p.before, p.after, p.changed_ratio) for p in pairs
        ]
        with self._session() as db:
            executions = AgentExecutionService(db)
            execution = executions.start(
                workflow_id,
                AGENT_TYPE,
                model=self._model,
                provider=self._provider,
                run_metadata={
                    "purpose": "screenshot_description",
                    "iteration": facts.get("iteration"),
                    "pages": len(described),
                },
            )
            db.commit()
            try:
                result = self._agent.describe(described)
            except Exception as exc:
                executions.fail(execution, f"{type(exc).__name__}: {exc}")
                db.commit()
                raise
            tokens_in = sum(r.usage.input_tokens or 0 for r in result.responses) or None
            tokens_out = sum(r.usage.output_tokens or 0 for r in result.responses) or None
            cost = sum(r.estimated_cost_usd or 0 for r in result.responses)
            estimated = Decimal(str(cost)) if cost else None
            if result.description is None:
                message = result.error or "no valid answer"
                executions.fail(
                    execution,
                    message,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    estimated_cost=estimated,
                )
                db.commit()
                return [], f"description unavailable: {scrub(message)}"[:400]
            executions.complete(
                execution,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                estimated_cost=estimated,
            )
            db.commit()
        texts = [
            Description(
                route=scrub(page.route)[:300],
                viewport=page.viewport,
                summary=scrub(page.summary)[:600],
                changes=[scrub(change)[:200] for change in page.changes][:8],
            )
            for page in result.description.pages
        ]
        return texts, None
