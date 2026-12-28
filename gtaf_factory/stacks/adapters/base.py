"""The adapter contracts.

Phase 0 needs only ``LanguageRules``: per-language text patterns the deterministic checks use
(``gtaf_factory.validation_engine.checks.diff_hygiene``). Later phases add structure extraction, UI inventory,
test-report parsing and runtime drivers to ``StackAdapters`` without changing callers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LanguageRules:
    """What a deterministic check needs to know about one language.

    ``swallow_patterns`` match a *new* error handler that hides the error: an empty handler, or one
    that only logs or prints it. They run over the added code of one hunk joined into one string
    (multi-line, so ``catch (e) {\\n print(e);\\n}`` matches). ``test_declarations`` match the
    line that declares one test (``testWidgets(``, ``def test_``, ``it(``, ``@Test``).
    """

    name: str
    extensions: tuple[str, ...]
    swallow_patterns: tuple[re.Pattern[str], ...] = ()
    test_declarations: tuple[re.Pattern[str], ...] = ()
    #: Line-comment prefix, so a commented-out handler is not taken for code.
    line_comment: str = "//"


@dataclass(frozen=True)
class StackAdapters:
    """The adapters selected for a stack (``generic`` unless a stack registers its own)."""

    name: str
    languages: tuple[LanguageRules, ...] = field(default_factory=tuple)

    def for_path(self, path: str) -> LanguageRules | None:
        lowered = path.lower()
        for rules in self.languages:
            if lowered.endswith(rules.extensions):
                return rules
        return None
