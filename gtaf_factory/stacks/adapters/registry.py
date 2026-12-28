"""Which adapters a stack uses.

Keyed by toolchain name (``sandbox/toolchains/<name>.yaml``). Phase 0 registers none of its own,
so every stack gets ``generic``; a stack-specific module is added here, never named from YAML.
"""

from __future__ import annotations

from gtaf_factory.stacks.adapters.base import LanguageRules, StackAdapters
from gtaf_factory.stacks.adapters.generic import GENERIC

_BY_TOOLCHAIN: dict[str, StackAdapters] = {}


def adapters_for(toolchain: str | None = None) -> StackAdapters:
    """The adapters of ``toolchain``, or ``generic`` when it has none of its own."""
    return _BY_TOOLCHAIN.get(toolchain or "", GENERIC)


def language_for_path(path: str, toolchain: str | None = None) -> LanguageRules | None:
    """The language rules for a file (by extension), or ``None`` for one no rules cover."""
    return adapters_for(toolchain).for_path(path)
