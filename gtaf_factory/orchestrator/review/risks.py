"""What a change puts at risk, for the Reviewer (WS5).

In the audit of six Flutter merge requests the Reviewer passed changes that removed existing
navigation  and changed a formatter used by five screens for two : it saw the diff
and the changed files, not the code that used what changed, nor what the diff took away. This
gathers, without a model:

* the impact analysis the engineering run recorded (callers of what the story touches);
* the checklist for the story's kinds of change (``policies/checklists``);
* the behaviour the story declares it changes, and the behaviour it says must not change;
* the behaviour the diff removes: deleted tests, deleted navigation, handlers and routes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from gtaf_factory.orchestrator.impact import render_impact
from gtaf_factory.policy_engine.checklists import checklist_for, render_checklist

MAX_REMOVED = 20
_REMOVED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("test", re.compile(r"^\s*(?:test|testWidgets|it|describe)\s*\(|^\s*def\s+test_|@Test\b")),
    (
        "navigation",
        re.compile(
            r"\b(?:Navigator\.|openRoute|MaterialPageRoute|router\.push|navigate\(|<Link\b)"
        ),
    ),
    ("handler", re.compile(r"\b(?:onTap|onPressed|onClick|onSubmit|addEventListener)\b")),
    ("route", re.compile(r"@(?:app|router)\.(?:get|post|put|delete|patch)\(|\bpath:\s*['\"]")),
)


def removed_behaviours(patches: Iterable[tuple[str, str]]) -> list[str]:
    """``path:kind: line`` for each removed line that carried behaviour (capped)."""
    out: list[str] = []
    for path, patch in patches:
        added = {ln[1:].strip() for ln in patch.splitlines() if ln.startswith("+")}
        for line in patch.splitlines():
            if not line.startswith("-") or line.startswith("---"):
                continue
            text = line[1:].strip()
            if not text or text in added:  # moved or re-indented, not removed
                continue
            for kind, pattern in _REMOVED_PATTERNS:
                if pattern.search(text):
                    out.append(f"{path} [{kind}] removed: {text[:140]}")
                    break
            if len(out) >= MAX_REMOVED:
                return out
    return out


def build_risk_notes(
    story: Mapping[str, Any],
    impact: Mapping[str, Any] | None,
    patches: Iterable[tuple[str, str]],
    toolchain: str | None = None,
) -> str:
    parts: list[str] = []
    if impact:
        text = render_impact(impact)
        if text:
            parts.append(text)
    lists = checklist_for(story.get("tags") or [], toolchain)
    if lists:
        parts.append(render_checklist(lists, for_reviewer=True))
    changes = [c for c in story.get("behaviour_changes") or [] if isinstance(c, Mapping)]
    if changes:
        parts.append(
            "Behaviour the story declares it changes:\n"
            + "\n".join(
                f"- [{c.get('kind')}] {c.get('target')}: {c.get('before') or '-'} -> "
                f"{c.get('after') or '-'}"
                for c in changes
            )
        )
    if story.get("preserved_behaviours"):
        parts.append(
            "Behaviour the story says must not change:\n"
            + "\n".join(f"- {b}" for b in story["preserved_behaviours"])
        )
    removed = removed_behaviours(patches)
    if removed:
        parts.append(
            "Behaviour the diff removes (check that the story declares each one):\n"
            + "\n".join(f"- {r}" for r in removed)
        )
    return "\n\n".join(parts)
