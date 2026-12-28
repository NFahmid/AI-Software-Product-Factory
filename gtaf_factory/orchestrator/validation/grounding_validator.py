"""Grounding: a story or design must agree with the repository it will be built in (WS2).

The audit of six Flutter merge requests found requirements that contradicted the code they were for:
a design that took ``Event.year`` for a String "5 AH" (an ``int?`` CE year), a story that
re-specified Next/Previous navigation as if new, a story that reused "bookmark" though the code
used it for last-read. The pinned repository profile (v5) now measures those facts and gives each
an id; this module checks a story or design against them:

Story (errors, returned to the PM model as correction feedback):
* every cited fact id resolves;
* ``overlaps`` is stated (``[{"fact_id": "none", ...}]`` when nothing overlaps);
* a domain word the code already uses (``term:bookmark``) is named in ``overlaps``.

Story (report, stored on the story for the approver): code-like names in the text the profile does
not know, and the facts cited.

Design (errors):
* each ``data_contracts`` field exists with the type the profile gives it;
* a field the code shows through a formatter is shown through it (``format_via``);
* scenarios that use a contract field use at least one real value when the profile has them;
* a story's behaviour changes have a ``new_behaviour`` scenario, its preserved behaviours a
  ``preserved_behaviour`` one, and each invariant it touches a scenario that names it.

Nothing here runs without v5 grounding facts: an older profile, or none, skips every rule.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from gtaf_factory.orchestrator.validation.validation_models import (
    ValidationError,
    ValidationErrorCode,
    ValidationResult,
)
from gtaf_factory.schemas.repo_profile import GroundingFacts

_WORD_RE = re.compile(r"[A-Za-z]{4,}")
# Ordinary English words that happen to be part of code names (``LastRead``, ``ReminderTime``,
# ``UserDataProvider``). A story that says "read" or "time" in a sentence has not said it means the
# code's ``LastRead``; demanding an overlap for such a word failed real stories on the first
# attempts for no gain. For these words the story must name one of the term's code symbols before
# an overlap is asked for. Domain words (chapter, event, bookmark, era) are not listed: a story
# about them does overlap what the code already has.
_COMMON_WORDS = frozenset(
    {
        "last", "read", "reading", "local", "title", "user", "users", "time", "times", "size",
        "font", "text", "name", "date", "data", "item", "items", "list", "view", "home", "save",
        "show", "open", "close", "next", "previous", "first", "number", "count", "value", "label",
        "color", "colour", "theme", "type", "state", "page", "screen", "button", "icon", "info",
        "main", "base", "line", "mode", "level", "order", "other", "same", "side", "tags",
    }
)  # fmt: skip
# Code-like names in prose: ``Event.year``, ``EventPage``, ``hijri_year``, ``ceYear``.
_CODE_NAME_RE = re.compile(
    r"\b(?:[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+|[A-Z]\w*\.[a-z]\w*|[a-z]+_[a-z_]+|[a-z]+[A-Z]\w+)\b"
)


def _err(path: str, message: str) -> ValidationError:
    return ValidationError(path=path, code=ValidationErrorCode.INVALID_REFERENCE, message=message)


def _known_names(grounding: GroundingFacts) -> set[str]:
    names: set[str] = set()
    for f in grounding.fields:
        names.update({f.entity, f.name, f"{f.entity}.{f.name}"})
    for t in grounding.glossary:
        names.update(t.symbols)
    for e in grounding.entry_points:
        names.add(e.name)
    for fm in grounding.formatters:
        names.add(fm.name)
    return names


def _story_text(content: Mapping[str, Any]) -> str:
    parts = [str(content.get(k) or "") for k in ("title", "i_want", "so_that")]
    parts += [str(c) for c in content.get("acceptance_criteria") or []]
    return "\n".join(parts)


def _requested_text(content: Mapping[str, Any]) -> str:
    """What the story asks for: title, wish and acceptance criteria. Not ``so_that``, which only
    gives the reason and is full of ordinary words."""
    parts = [str(content.get(k) or "") for k in ("title", "i_want")]
    parts += [str(c) for c in content.get("acceptance_criteria") or []]
    return "\n".join(parts)


def _cited_ids(content: Mapping[str, Any]) -> list[tuple[str, str]]:
    cited: list[tuple[str, str]] = []
    touches = content.get("touches") or {}
    if isinstance(touches, Mapping):
        for key in ("entry_points", "entities", "fields", "invariants"):
            for value in touches.get(key) or []:
                cited.append((f"touches.{key}", str(value)))
    for index, overlap in enumerate(content.get("overlaps") or []):
        if isinstance(overlap, Mapping) and str(overlap.get("fact_id")) != "none":
            cited.append((f"overlaps[{index}].fact_id", str(overlap.get("fact_id"))))
    for index, change in enumerate(content.get("behaviour_changes") or []):
        target = str(change.get("target") or "") if isinstance(change, Mapping) else ""
        if ":" in target:  # a fact id; a short free-text name is allowed
            cited.append((f"behaviour_changes[{index}].target", target))
    return cited


def validate_story_grounding(
    content: Mapping[str, Any], grounding: GroundingFacts | None, *, strict: bool = True
) -> ValidationResult:
    """Check a story against the repository's facts.

    Cited ids must exist and the overlaps must be stated, on every attempt. ``strict`` adds the
    demand for an overlap for each repository term the story's words happen to contain (the
    story says "read" or "time", and the code has a ``LastRead``): retries ask for it, the last
    attempt does not insist, so a story that is right is not lost to a long list of common words.
    """
    if grounding is None or not grounding.fact_ids():
        return ValidationResult.ok()
    known = grounding.fact_ids()
    errors: list[ValidationError] = []
    for path, fact_id in _cited_ids(content):
        if fact_id not in known:
            errors.append(
                _err(
                    path,
                    f"'{fact_id}' is not a fact of the repository profile. Cite an id exactly as "
                    "the grounding facts list it, or leave it out.",
                )
            )
    overlaps = [o for o in content.get("overlaps") or [] if isinstance(o, Mapping)]
    if not overlaps:
        errors.append(
            _err(
                "overlaps",
                "State what this story overlaps in the repository: each existing screen, feature "
                "or domain term it extends, replaces or conflicts with (with its fact id), or "
                '[{"fact_id": "none", "relation": "none"}] when it overlaps nothing.',
            )
        )
    cited_terms = {str(o.get("fact_id")) for o in overlaps}
    requested = _requested_text(content)
    words = {w.lower() for w in _WORD_RE.findall(requested)}
    for term in grounding.glossary if strict else ():
        if term.term in _COMMON_WORDS:
            # an ordinary word: only when the story names one of the code symbols that has it
            if not any(symbol in requested for symbol in term.symbols):
                continue
        elif term.term not in words:
            continue
        if term.id not in cited_terms and len(term.symbols) >= 1:
            symbols = {s for s in term.symbols}
            if not any(str(o.get("fact_id")).split(":")[-1] in symbols for o in overlaps):
                errors.append(
                    _err(
                        "overlaps",
                        f"The story says '{term.term}', which the code already uses "
                        f"({', '.join(term.symbols[:5])}). Add an overlap for {term.id} saying "
                        "whether the story extends, replaces or conflicts with it.",
                    )
                )
    return ValidationResult.failed(errors) if errors else ValidationResult.ok()


def story_grounding_report(
    content: Mapping[str, Any], grounding: GroundingFacts | None, profile_id: str | None = None
) -> dict[str, Any] | None:
    """What the approver is shown: the facts cited and the names the profile does not know."""
    if grounding is None or not grounding.fact_ids():
        return None
    known = _known_names(grounding)
    unverified = sorted({n for n in _CODE_NAME_RE.findall(_story_text(content)) if n not in known})
    return {
        "profile_id": profile_id,
        "facts_cited": sorted({fid for _, fid in _cited_ids(content)}),
        "unverified_names": unverified[:30],
        "behaviour_changes": len(content.get("behaviour_changes") or []),
        "conflicts": [
            str(o.get("fact_id"))
            for o in content.get("overlaps") or []
            if isinstance(o, Mapping) and o.get("relation") in {"replaces", "conflicts"}
        ],
    }


def _usable_sample(value: str | None) -> bool:
    """A value a design can be asked to reuse as it is: whole, and not a long text.

    The profile cuts long values at 60 characters and ends them with "..." (minimum and maximum
    of a text column are always such cuts, for a field that holds paragraphs of text), and keeps
    empty strings. Asking a model to type a cut-off paragraph, or an empty string, back
    exactly is a demand it cannot meet, and it failed a design for it.
    """
    if value is None or value == "[masked]":
        return False
    return bool(value.strip()) and not value.endswith(("...", "…"))


def _samples_for(field_name: str, grounding: GroundingFacts) -> set[str]:
    values: set[str] = set()
    for source in grounding.data_sources:
        for table in source.tables:
            for column in table.columns:
                if column.name.lower() == field_name.lower():
                    values.update(v for v in column.samples if _usable_sample(v))
                    values.update(
                        v for v in (column.minimum, column.maximum) if v and _usable_sample(v)
                    )
    return values


def _norm_type(value: str) -> str:
    return re.sub(r"\s+", "", value).lower()


def validate_design_grounding(
    content: Mapping[str, Any],
    story: Mapping[str, Any] | None,
    grounding: GroundingFacts | None,
    *,
    strict: bool = True,
) -> ValidationResult:
    """Check a design against the repository's facts.

    What the code declares is always checked: a field that exists, its type, the formatter it is
    shown through. ``strict`` adds what makes a design better but cannot make it wrong: real data
    values in the scenarios, scenarios for the behaviour a story changes or keeps, one per
    invariant it touches. Retries ask for them; the last attempt does not insist (a design that is
    right about the code is worth more than a failed workflow).
    """
    if grounding is None or not grounding.fact_ids():
        return ValidationResult.ok()
    errors: list[ValidationError] = []
    fields = {f.id: f for f in grounding.fields}
    formatter_of = {fid: fm.id for fm in grounding.formatters for fid in fm.fields}
    scenarios = [s for s in content.get("test_scenarios") or [] if isinstance(s, Mapping)]
    used_values = {str(v) for s in scenarios for v in s.get("fixture_values") or []}
    for index, contract in enumerate(content.get("data_contracts") or []):
        if not isinstance(contract, Mapping):
            continue
        field_id = str(contract.get("field_id") or "")
        field = fields.get(field_id)
        path = f"data_contracts[{index}]"
        if field is None:
            errors.append(
                _err(
                    f"{path}.field_id",
                    f"'{field_id}' is not a field the repository declares. Use the fields listed "
                    "in the grounding facts (fld:<Entity>.<field>).",
                )
            )
            continue
        if field.type != "inferred" and _norm_type(str(contract.get("type") or "")) != _norm_type(
            field.type
        ):
            errors.append(
                _err(
                    f"{path}.type",
                    f"{field_id} is declared as '{field.type}' in {field.path}, not "
                    f"'{contract.get('type')}'. Design against the type the code has.",
                )
            )
        formatter = formatter_of.get(field_id)
        if formatter and contract.get("format_via") != formatter:
            errors.append(
                _err(
                    f"{path}.format_via",
                    f"The code shows {field_id} through {formatter}; set format_via to "
                    f"'{formatter}' and keep using it, or say in deviations why not.",
                )
            )
        real = _samples_for(field.name, grounding)
        if strict and real and scenarios and not (used_values & real):
            shown = ", ".join(sorted(real)[:6])
            errors.append(
                _err(
                    "test_scenarios",
                    f"No scenario uses a real value of {field_id}; the repository's data holds "
                    f"{shown}. Put at least one of them (and the boundaries) in fixture_values.",
                )
            )
    if story and strict:
        intents = {s.get("intent") for s in scenarios}
        if story.get("behaviour_changes") and "new_behaviour" not in intents:
            errors.append(
                _err(
                    "test_scenarios",
                    "The story changes existing behaviour: add a scenario with intent "
                    "'new_behaviour' for each change (it must fail on the code before the change).",
                )
            )
        if story.get("preserved_behaviours") and "preserved_behaviour" not in intents:
            errors.append(
                _err(
                    "test_scenarios",
                    "The story names behaviour that must not change: add a scenario with intent "
                    "'preserved_behaviour' for it (it must pass on the code before the change).",
                )
            )
        touches = story.get("touches") or {}
        invariants = touches.get("invariants") if isinstance(touches, Mapping) else None
        scenario_text = " ".join(
            " ".join([str(s.get("description") or ""), *map(str, s.get("steps") or [])])
            for s in scenarios
        ).lower()
        for inv_id in invariants or []:
            key = str(inv_id).split(":")[-1].lower()
            if key and key not in scenario_text and str(inv_id).lower() not in scenario_text:
                errors.append(
                    _err(
                        "test_scenarios",
                        f"The story touches {inv_id}; add a scenario that checks it holds (for a "
                        f"scope, switch the {key} and check the result follows).",
                    )
                )
    return ValidationResult.failed(errors) if errors else ValidationResult.ok()
