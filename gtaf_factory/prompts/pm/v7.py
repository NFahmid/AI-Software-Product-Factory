"""Product Manager Agent prompt, version 7.

Version 6 plus rule 15, from a school-app evaluation: the request said teachers and students
"may only see what concerns them". The story turned that into a role table and nobody was told that
the sentence had other readings; the result let any teacher list every student with address and
guardian phone number. Rule 15 makes the PM find the sentences of the request that can be built more
than one way and ask the person approving the story about each, quoting the sentence and saying
which reading it chose, instead of choosing silently. The questions appear on the approval card
(``open_questions``) and ``gtaf_factory.orchestrator.validation.ambiguity_validator`` checks that they are there.

Built from v6 by exact replacement (the anchor is asserted).
"""

from typing import Final

from gtaf_factory.prompts.pm.v6 import render_system_prompt as _render_v6

PROMPT_VERSION: Final = "pm-v7"

_RULE_ANCHOR: Final = "asks whether to change it or leave it as it is.\n"
_RULE_15: Final = (
    "asks whether to change it or leave it as it is.\n"
    "15. Ambiguity: read the user's request for sentences that can be built in more than one way: "
    'phrases such as "only what concerns them", "the right role", "appropriate", "properly", '
    '"as needed", "etc.", "similar to", "secure", or a rule with no stated subject or limit. For '
    'each one add an entry to "open_questions" in exactly this form: AMBIGUOUS: "<the sentence, '
    'quoted>" - I assumed <what this story builds>; the other reading is <what else it could '
    'mean>. Which do you want? Write the assumption you chose into "assumptions" and make the '
    "acceptance criteria check it, so the person can see and change it. Never settle an ambiguous "
    "sentence silently, and do not ask about what the repository profile already answers.\n"
)


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"pm-v6 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


def render_system_prompt() -> str:
    """Return the PM Agent's version-7 system prompt text."""
    return _replace_once(_render_v6(), _RULE_ANCHOR, _RULE_15)
