"""Impact analysis: the code that uses what a story touches, found in the checkout (WS2).

A story that changes navigation, a display format or a stored field changes every place that uses
it. In the audit of six Flutter merge requests, a date formatter used by five screens was changed for
two, and a navigation rule used by a whole book was replaced for one chapter;
neither the Engineer nor the Reviewer was shown the other callers. This finds them, by plain text
search in the engineering checkout, for the facts the story and design cite:

* ``fld:<Entity>.<field>``: uses of ``.<field>`` in files that also name ``<Entity>``;
* ``fmt:<name>``: the formatter's call sites;
* ``ep:screen:<Name>`` / other entry points: where the screen is constructed or navigated to;
* ``inv:...``: the profile's own examples of the rule;
* ``term:<word>``: the symbols that already carry the word.

No model, no network. The result is capped and is a lead for the agents, not a proof.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from gtaf_factory.agents.repo_profile.grounding import _all_files, _code_files
from gtaf_factory.schemas.repo_profile import GroundingFacts

MAX_TARGETS = 20
MAX_USAGES = 12


def _cited(story: Mapping[str, Any], design: Mapping[str, Any]) -> list[str]:
    ids: list[str] = []
    touches = story.get("touches") or {}
    if isinstance(touches, Mapping):
        for key in ("entry_points", "entities", "fields", "invariants"):
            ids.extend(str(v) for v in touches.get(key) or [])
    for overlap in story.get("overlaps") or []:
        if isinstance(overlap, Mapping) and str(overlap.get("fact_id")) != "none":
            ids.append(str(overlap.get("fact_id")))
    for change in story.get("behaviour_changes") or []:
        if isinstance(change, Mapping) and ":" in str(change.get("target") or ""):
            ids.append(str(change["target"]))
    for contract in design.get("data_contracts") or []:
        if isinstance(contract, Mapping):
            ids.append(str(contract.get("field_id") or ""))
            if contract.get("format_via"):
                ids.append(str(contract["format_via"]))
    return list(dict.fromkeys(i for i in ids if i))


def _search(
    texts: Mapping[str, str], pattern: re.Pattern[str], must_mention: str | None = None
) -> list[str]:
    hits: list[str] = []
    for path, text in texts.items():
        if must_mention and must_mention not in text:
            continue
        for match in pattern.finditer(text):
            hits.append(f"{path}:{text.count(chr(10), 0, match.start()) + 1}")
            if len(hits) >= MAX_USAGES * 4:
                return hits
    return hits


def impact_for(
    workspace: Path,
    story: Mapping[str, Any],
    design: Mapping[str, Any],
    grounding: GroundingFacts | None,
) -> dict[str, Any]:
    """``{"targets": [{fact_id, usages, count, note}]}`` for every fact the story/design cite."""
    cited = _cited(story, design)
    if not cited:
        return {"targets": []}
    names = _code_files(_all_files(workspace))
    texts: dict[str, str] = {}
    for name in names:
        try:
            texts[name] = (workspace / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    invariants = {i.id: i for i in (grounding.invariants if grounding else [])}
    glossary = {t.id: t for t in (grounding.glossary if grounding else [])}
    targets: list[dict[str, Any]] = []
    for fact_id in cited[:MAX_TARGETS]:
        kind, _, rest = fact_id.partition(":")
        usages: list[str] = []
        note = ""
        if kind == "fld" and "." in rest:
            entity, field = rest.split(".", 1)
            usages = _search(texts, re.compile(rf"\.{re.escape(field)}\b"), must_mention=entity)
        elif kind == "ent":
            usages = _search(texts, re.compile(rf"\b{re.escape(rest)}\b"))
        elif kind == "fmt":
            usages = _search(texts, re.compile(rf"\b{re.escape(rest)}\s*\("))
        elif kind == "ep":
            name = rest.split(":", 1)[-1]
            if re.fullmatch(r"\w+", name):
                usages = _search(texts, re.compile(rf"\b{re.escape(name)}\s*\("))
        elif kind == "inv" and fact_id in invariants:
            usages = list(invariants[fact_id].examples)
            note = invariants[fact_id].statement
        elif kind == "term" and fact_id in glossary:
            symbols = glossary[fact_id].symbols
            note = "already named in: " + ", ".join(symbols)
            for symbol in symbols[:4]:
                usages.extend(_search(texts, re.compile(rf"\b{re.escape(symbol)}\b")))
        targets.append(
            {
                "fact_id": fact_id,
                "count": len(usages),
                "usages": usages[:MAX_USAGES],
                "note": note,
            }
        )
    return {"targets": targets}


def render_impact(impact: Mapping[str, Any]) -> str:
    """The impact as text for the Engineer and the Reviewer."""
    targets = impact.get("targets") or []
    if not targets:
        return ""
    lines = [
        "Impact: the code that uses what this story touches. Every use listed must keep working "
        "unless the story declares the change (behaviour_changes); check each one."
    ]
    for t in targets:
        more = t["count"] - len(t["usages"])
        where = ", ".join(t["usages"]) or "(no use found in the code)"
        suffix = f" and {more} more" if more > 0 else ""
        note = f" ({t['note']})" if t.get("note") else ""
        lines.append(f"- {t['fact_id']}{note}: {t['count']} use(s): {where}{suffix}")
    return "\n".join(lines)
