"""The Product Manager Agent.

See ``gtaf_factory.agents.pm.agent.PMAgent`` for the entry point and ``gtaf_factory.agents.pm.
input`` for its two supported input shapes.
"""

from gtaf_factory.agents.pm.agent import AGENT_TYPE, PMAgent, PMAgentOutput
from gtaf_factory.agents.pm.input import (
    PMAgentInput,
    PMRevisionContext,
    ProblemStatementInput,
    ResearchArtefactInput,
)

__all__ = [
    "AGENT_TYPE",
    "PMAgent",
    "PMAgentInput",
    "PMAgentOutput",
    "PMRevisionContext",
    "ProblemStatementInput",
    "ResearchArtefactInput",
]
