"""The Investigator Agent: what the existing code does, before a story is designed."""

from gtaf_factory.agents.investigator.agent import (
    AGENT_TYPE,
    InvestigationParseError,
    InvestigatorAgent,
    InvestigatorOutput,
    parse_investigation,
)

__all__ = [
    "AGENT_TYPE",
    "InvestigationParseError",
    "InvestigatorAgent",
    "InvestigatorOutput",
    "parse_investigation",
]
