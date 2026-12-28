"""Per-agent tool allowlists.

Agents never talk to GitLab or Docker (``NEVER_ALLOWED_TOOLS``). The coding
harness receives a ``HarnessToolPolicy``; mapping it onto the harness's own
permission settings (OpenCode) is a later task, so no harness configuration is
written here.
"""

from __future__ import annotations

from dataclasses import dataclass

from gtaf_factory.policy_engine import rules
from gtaf_factory.policy_engine.commands import CommandVerdict
from gtaf_factory.policy_engine.invariants import KNOWN_AGENTS, KNOWN_TOOLS, NEVER_ALLOWED_TOOLS
from gtaf_factory.policy_engine.models import ToolsPolicy


@dataclass(frozen=True)
class HarnessToolPolicy:
    """What the coding harness may let the engineer agent do."""

    allow_file_read: bool
    allow_file_write: bool
    allow_file_edit: bool
    allow_shell: bool
    allow_git_read: bool
    shell_context: str | None
    allow_network_tools: bool = False  # never configurable


def evaluate_tool(agent: str, tool: str, policy: ToolsPolicy) -> CommandVerdict:
    if tool in NEVER_ALLOWED_TOOLS:
        return CommandVerdict(False, rules.TOOL_NEVER_ALLOWED, f"tool {tool!r} is never allowed")
    if agent not in KNOWN_AGENTS or agent not in policy.agents:
        return CommandVerdict(False, rules.TOOL_UNKNOWN, f"unknown agent {agent!r}")
    if tool not in KNOWN_TOOLS:
        return CommandVerdict(False, rules.TOOL_UNKNOWN, f"unknown tool {tool!r}")
    if tool not in policy.agents[agent].allowed:
        return CommandVerdict(
            False, rules.TOOL_NOT_ALLOWED, f"agent {agent!r} may not use {tool!r}"
        )
    return CommandVerdict(True)


def harness_tool_policy(policy: ToolsPolicy) -> HarnessToolPolicy:
    engineer = policy.agents.get("engineer")
    allowed = set(engineer.allowed) if engineer else set()
    return HarnessToolPolicy(
        allow_file_read="file_read" in allowed,
        allow_file_write="file_write" in allowed,
        allow_file_edit="file_edit" in allowed,
        allow_shell="shell" in allowed,
        allow_git_read="git_read" in allowed,
        shell_context=engineer.shell_context if engineer else None,
    )
