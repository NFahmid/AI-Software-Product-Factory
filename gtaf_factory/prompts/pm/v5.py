"""Product Manager Agent prompt, version 5.

Version 4 plus grounding in the repository. The audit of
six Flutter merge requests found stories that re-specified behaviour that already existed (Next and
Previous navigation), reused a word the code already used for something else ("bookmark" meant
last-read) and named fields that did not exist. The profile now gives the PM measured facts with ids
(``fld:Event.year``, ``ep:screen:ReadingView``, ``term:bookmark``, ``inv:scope:book``):

* rule 10: the story says what it touches, by fact id;
* rule 11: it states its overlaps with what exists (``none`` explicitly), and every change to
  existing behaviour as before -> after, plus the behaviour that must not change;
* rule 12: unclear points become open questions instead of guesses.

The new fields are checked by ``gtaf_factory.orchestrator.validation.grounding_validator``. The story id is
assigned by the orchestrator (``gtaf_factory.orchestrator.traceability.ids``); the model's is replaced.
Built from v4 by exact replacement (each anchor is asserted).
"""

from typing import Final

from gtaf_factory.prompts.pm.v4 import render_system_prompt as _render_v4

PROMPT_VERSION: Final = "pm-v5"

_RULE_ANCHOR: Final = "non-goal.\n"
_RULES_10_12: Final = (
    "non-goal.\n"
    "10. Grounding: when the repository profile lists grounding facts, use their ids. In "
    '"touches", list the entry points (ep:...), entities (ent:...), fields (fld:...) and '
    "invariants (inv:...) the story involves, copied exactly. Never name a field, screen or class "
    'that is not in the facts unless the story creates it; then say so in "assumptions".\n'
    '11. Existing behaviour: in "overlaps", name every existing screen, feature or domain word '
    "(term:...) the story extends, replaces or conflicts with, with its fact id and a note; when "
    'it overlaps nothing, give exactly [{"fact_id": "none", "relation": "none", "note": ""}]. If '
    "the story asks for behaviour that already exists in a different form, it is a change, not a "
    'new feature: describe it in "behaviour_changes" as before -> after (kind "changed", '
    '"removed" or "added"). List in "preserved_behaviours" what must keep working exactly as '
    'today. Set "tags" to the kinds of change involved.\n'
    "12. Where the problem statement and the repository disagree, or a detail is not settled, "
    'add an entry to "open_questions" instead of guessing.\n'
)
_SKELETON_ANCHOR: Final = (
    '    "source_opportunity_ids": ["OPP-001"],\n'
    '    "source_research_ids": ["<given research id>", ...]\n'
    "  }\n"
    "}"
)
_SKELETON_V5: Final = (
    '    "source_opportunity_ids": ["OPP-001"],\n'
    '    "source_research_ids": ["<given research id>", ...],\n'
    '    "touches": {"entry_points": ["ep:..."], "entities": ["ent:..."], "fields": ["fld:..."], '
    '"invariants": ["inv:..."]},\n'
    '    "overlaps": [{"fact_id": "<fact id or none>", "relation": "extends" | "replaces" | '
    '"conflicts" | "none", "note": "<how>"}],\n'
    '    "behaviour_changes": [{"target": "<fact id>", "kind": "added" | "changed" | "removed", '
    '"before": "<today>", "after": "<after this story>"}],\n'
    '    "preserved_behaviours": ["<existing behaviour that must not change>", ...],\n'
    '    "tags": ["persistence" | "lifecycle" | "navigation" | "async_side_effects" | "scope" | '
    '"a11y" | "i18n" | "settings" | "data_display" | "forms", ...],\n'
    '    "open_questions": ["<question>", ...]\n'
    "  }\n"
    "}"
)


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"pm-v4 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


def render_system_prompt() -> str:
    """Return the PM Agent's version-5 system prompt text."""
    text = _render_v4()
    text = _replace_once(text, _RULE_ANCHOR, _RULES_10_12)
    return _replace_once(text, _SKELETON_ANCHOR, _SKELETON_V5)
