"""Product Manager Agent prompt, version 8.

Version 7 plus rule 16, from the re-run of the school-app stories: asked to protect school records
("only logged-in users with the right role should see or change this"), the PM saw the ambiguity,
asked about it correctly, and then built the narrower reading (any login) and marked the role rule
"out of scope, deferred to a future story". The person approving saw the question, but nothing in
the story built the sentence they had written. Rule 16: a sentence of the request is built by this
story; when it has two readings, build the one that satisfies it more fully (for who may do what,
the stricter one) and put the looser reading in the open question. The request coverage validator
refuses a requirement left out "for a future story" on the earlier attempts.

Built from v7 by exact replacement (the anchor is asserted).
"""

from typing import Final

from gtaf_factory.prompts.pm.v7 import render_system_prompt as _render_v7

PROMPT_VERSION: Final = "pm-v8"

_ANCHOR: Final = "do not ask about what the repository profile already answers.\n"
_RULE_16: Final = (
    "do not ask about what the repository profile already answers.\n"
    "16. Do not shrink the request: every sentence of it that states a rule, a restriction or a "
    "behaviour is built by this story and checked by an acceptance criterion. Never mark one "
    '"out_of_scope" because it is larger, harder or "for a future story": the person wrote it in '
    "this request. out_of_scope is only for what the request does not ask for, or for a sentence "
    "that contradicts another one. When a sentence has two readings (rule 15), build the reading "
    "that satisfies it more fully: for who may see or do what, the stricter reading (the role "
    'rules, not just "logged in"); for what is shown, the narrower exposure. Put the looser '
    'reading in the open question as "the other reading".\n'
)


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"pm-v7 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


def render_system_prompt() -> str:
    """Return the PM Agent's version-8 system prompt text."""
    return _replace_once(_render_v7(), _ANCHOR, _RULE_16)
