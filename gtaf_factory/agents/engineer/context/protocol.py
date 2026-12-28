"""The shape of an assembler the Engineering Agent can be given.

Defined here (not imported from ``orchestrator``) so the agent layer stays free of
database and orchestration imports; the orchestrator supplies the concrete assembler.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Protocol

from gtaf_factory.agents.engineer.context.models import AssembledContext


class ContextAssembler(Protocol):
    def __call__(self, workflow_id: uuid.UUID, iteration: int, workspace: Path) -> AssembledContext:
        """Build the ``CodingTask`` (and manifest) for ``iteration`` in ``workspace``."""
        ...
