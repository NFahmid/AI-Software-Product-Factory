"""Builders for the traceability tests.

``NodeFactory`` makes hand-built ``TraceNode`` graphs (no database), with a clock that moves one
second per node so "newest version that existed when the child was written" is well defined.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.traceability.graph import TraceGraph
from gtaf_factory.orchestrator.traceability.models import TraceNode

T = ArtefactType
BASE_TIME = datetime(2026, 1, 1, tzinfo=UTC)


class NodeFactory:
    def __init__(self) -> None:
        self.nodes: list[TraceNode] = []
        self._tick = 0
        self.workflow_id = uuid.uuid4()

    def add(
        self,
        type: ArtefactType,
        *,
        parents: list[uuid.UUID | str] | None = None,
        lineage: uuid.UUID | None = None,
        version: int = 1,
        pins: dict[str, int] | None = None,
        iteration: int | None = None,
        display_id: str | None = None,
        facts: dict[str, Any] | None = None,
        at: datetime | None = None,
    ) -> TraceNode:
        self._tick += 1
        node = TraceNode(
            row_id=uuid.uuid4(),
            artefact_id=lineage or uuid.uuid4(),
            workflow_id=self.workflow_id,
            type=type,
            version=version,
            status="DRAFT",
            produced_by="tests",
            model_provider=None,
            prompt_version=None,
            created_at=at or BASE_TIME + timedelta(seconds=self._tick),
            parent_ids=tuple(str(p) for p in (parents or [])),
            pins=pins or {},
            display_id=display_id,
            iteration=iteration,
            facts=facts or {},
        )
        self.nodes.append(node)
        return node

    def graph(self) -> TraceGraph:
        return TraceGraph(self.nodes)

    def basic_chain(self) -> dict[str, TraceNode]:
        """research -> opportunity -> story -> design -> run -> ci -> review -> mr."""
        research = self.add(T.RESEARCH, display_id="R-001")
        opportunity = self.add(T.PRODUCT_OPPORTUNITY, parents=[research.artefact_id])
        story = self.add(T.USER_STORY, parents=[opportunity.artefact_id], display_id="US-001")
        design = self.add(T.DESIGN, parents=[story.artefact_id], display_id="DS-001")
        run = self.add(
            T.ENGINEERING_RUN,
            parents=[story.artefact_id, design.artefact_id],
            iteration=1,
            facts={"commit_sha": "a" * 40},
        )
        ci = self.add(T.CI_RESULT, parents=[run.artefact_id], iteration=1)
        review = self.add(
            T.REVIEW_REPORT,
            parents=[story.artefact_id, design.artefact_id, run.artefact_id, ci.artefact_id],
            iteration=1,
            facts={"decision": "passed"},
        )
        mr = self.add(
            T.MERGE_REQUEST,
            parents=[review.artefact_id, run.artefact_id],
            iteration=1,
            facts={"mr_iid": 7, "commit_sha": "a" * 40},
        )
        return {
            "research": research,
            "opportunity": opportunity,
            "story": story,
            "design": design,
            "run": run,
            "ci": ci,
            "review": review,
            "mr": mr,
        }
