"""Security and policy layer.

Policy files (``policies/*.yaml``) are loaded by a strict, fail-closed loader
into immutable models and enforced through ``PolicyEngine``. The five hard
restrictions live in ``invariants`` and cannot be configured. This package never
imports ``integrations`` or ``sandbox``; they import it. See ``docs/architecture.md`` (policy engine).
"""

from gtaf_factory.policy_engine.commands import CommandVerdict, parse_command_string
from gtaf_factory.policy_engine.engine import PolicyEngine, SandboxBaseline
from gtaf_factory.policy_engine.errors import PolicyError, PolicyLoadError, PolicyViolationError
from gtaf_factory.policy_engine.loader import PolicyFingerprint, load_policy
from gtaf_factory.policy_engine.models import RetryCategory, RetrySpec, ReviewLoopSpec
from gtaf_factory.policy_engine.selfcheck import SelfCheckFailed, assert_selfcheck_ok, run_selfcheck
from gtaf_factory.policy_engine.tools import HarnessToolPolicy

__all__ = [
    "CommandVerdict",
    "HarnessToolPolicy",
    "PolicyEngine",
    "PolicyError",
    "PolicyFingerprint",
    "PolicyLoadError",
    "PolicyViolationError",
    "RetryCategory",
    "RetrySpec",
    "ReviewLoopSpec",
    "SandboxBaseline",
    "SelfCheckFailed",
    "assert_selfcheck_ok",
    "load_policy",
    "parse_command_string",
    "run_selfcheck",
]
