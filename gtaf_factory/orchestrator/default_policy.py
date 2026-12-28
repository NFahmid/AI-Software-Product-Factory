"""The process-wide policy engine for orchestration code that is not handed one.

Loaded once from ``policies/`` (``PolicyEngine.from_directory``); a policy that does not load
raises, there is no fallback. Code that has an engine of its own (the API's, a test's) passes
it in instead and never reaches this.
"""

from __future__ import annotations

from functools import lru_cache

from gtaf_factory.policy_engine import PolicyEngine


@lru_cache(maxsize=1)
def default_policy() -> PolicyEngine:
    return PolicyEngine.from_directory()
