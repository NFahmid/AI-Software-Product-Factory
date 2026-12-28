"""Per-stack code adapters.

The stack YAML (``sandbox/toolchains/*.yaml``, ``gtaf_factory.stacks.registry``) stays data only: it may be
drafted by a model and must never point at code. What needs code to understand a stack (language
patterns today; structure extraction, UI inventory, test-report parsing and runtime drivers in later
phases) lives here, behind a small registry. A stack with no adapter of its own gets ``generic``.
"""

from gtaf_factory.stacks.adapters.base import LanguageRules, StackAdapters
from gtaf_factory.stacks.adapters.registry import adapters_for, language_for_path

__all__ = ["LanguageRules", "StackAdapters", "adapters_for", "language_for_path"]
