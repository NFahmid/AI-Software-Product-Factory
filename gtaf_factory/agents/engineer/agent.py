"""Thin Engineering Agent: build the task with the injected assembler, run the harness.

Deliberately knows nothing about OpenCode, Docker, Git, CI or the artefact store. It
imports only the abstract harness, the models and the assembler *protocol*; the
concrete harness and assembler are injected by the orchestrator.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.agents.engineer.context.models import AssembledContext
from gtaf_factory.agents.engineer.context.protocol import ContextAssembler
from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingTask,
    FailureCategory,
    failed_result,
)
from gtaf_factory.factory_common.redaction import get_logger

AGENT_TYPE = "engineer"

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class EngineeringRun:
    """What the agent was given and what the harness returned."""

    context: AssembledContext
    result: CodingResult


class EngineeringAgent:
    def __init__(self, harness: CodingHarness, assembler: ContextAssembler | None = None) -> None:
        self._harness = harness
        self._assembler = assembler

    def run(self, workflow_id: uuid.UUID, iteration: int, workspace: Path) -> EngineeringRun:
        """Assemble the context for ``iteration`` and run the harness on it.

        Context-assembly errors (an unapproved story, an incomplete design, an oversized
        context, ...) are precondition failures and propagate to the caller unchanged.
        """
        if self._assembler is None:
            raise RuntimeError("EngineeringAgent.run needs an assembler; use implement() instead")
        context = self._assembler(workflow_id, iteration, workspace)
        return EngineeringRun(context, self.implement(context.task, workspace))

    def implement(self, task: CodingTask, workspace: Path) -> CodingResult:
        """Run ``task`` through the harness; a harness that breaks its contract is contained."""
        harness_name = getattr(self._harness, "name", type(self._harness).__name__)
        try:
            return self._harness.run(task, workspace)
        except Exception as exc:  # contract violation: never let it crash the workflow
            logger.error("coding harness %s raised %s", harness_name, type(exc).__name__)
            return failed_result(
                task,
                harness_name=harness_name,
                category=FailureCategory.UNKNOWN,
                reason=f"harness raised {type(exc).__name__} (contract violation)",
            )
