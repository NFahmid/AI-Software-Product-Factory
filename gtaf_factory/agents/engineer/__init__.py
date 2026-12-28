"""Engineering Agent: coding-harness abstraction, models and a thin agent."""

from gtaf_factory.agents.engineer.agent import AGENT_TYPE, EngineeringAgent
from gtaf_factory.agents.engineer.harness import CodingHarness
from gtaf_factory.agents.engineer.models import (
    CodingResult,
    CodingStatus,
    CodingTask,
    FailureCategory,
)

__all__ = [
    "AGENT_TYPE",
    "CodingHarness",
    "CodingResult",
    "CodingStatus",
    "CodingTask",
    "EngineeringAgent",
    "FailureCategory",
]
