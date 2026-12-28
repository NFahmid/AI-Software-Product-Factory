"""Product Manager Agent prompt, version 6.

Version 5 plus two things the phone test of the factory's last six merge requests showed were
still going wrong:

* **The request is accounted for** (rule 13). A user asked for a bookmark button and a "My notes"
  screen; the story kept the note box and dropped the screen without saying so, and every later
  stage worked from the smaller story. Rule 13 makes the PM split the request into requirements,
  quote the request's words for each, and give each a status: covered (by numbered acceptance
  criteria), existing (the code already does it) or out of scope (with a reason). The approver sees
  that table. Parts left out are no longer ``DEFERRED:`` assumptions (version 4, rule 8); they are
  requirements with status ``out_of_scope``.
* **Existing features are named** (rule 14). Previous/Next buttons already existed in the app and
  the story asked for them again. A requirement the code already meets is ``existing``, appears in
  ``overlaps`` with relation ``exists``, and becomes an open question for the human.

Built from v5 by exact replacement (each anchor is asserted).
"""

from typing import Final

from gtaf_factory.prompts.pm.v5 import render_system_prompt as _render_v5

PROMPT_VERSION: Final = "pm-v6"

_RULE_ANCHOR: Final = 'add an entry to "open_questions" instead of guessing.\n'
_RULES_13_14: Final = (
    'add an entry to "open_questions" instead of guessing.\n'
    '13. Requirements: in "requirements", split the user\'s original request into the separate '
    "things it asks for: every screen, control, rule and behaviour it names, one entry each. Give "
    'each an id ("R1", "R2", ...), the requirement in one sentence ("text"), and the words of the '
    'request it comes from ("source_quote"). Every requirement has a status. "covered": at least '
    'one numbered acceptance criterion checks it, and "covered_by" lists those numbers (1-based, '
    'in the order of "acceptance_criteria"). "existing": the code already does it; say where in '
    '"reason". "out_of_scope": you leave it out of this story; give the "reason". The person '
    "approving this story reads this list next to their own request, so never fold a requested "
    "screen into a vaguer sentence and never leave part of the request off the list. Every "
    "acceptance criterion should check at least one requirement. Parts you leave out are "
    'requirements with status "out_of_scope", not "DEFERRED:" assumptions.\n'
    "14. Features that already exist: when the repository profile shows that the code already "
    "provides what the request asks for (a screen, control or behaviour), do not specify it again. "
    'Mark that requirement "existing" with where it is (the file or component name from the '
    'profile), add an entry to "overlaps" with relation "exists" and that fact id, and add an '
    'entry to "open_questions" that names it and asks whether to change it or leave it as it is.\n'
)
_SKELETON_ANCHOR: Final = '    "open_questions": ["<question>", ...]\n  }\n}'
_SKELETON_V6: Final = (
    '    "open_questions": ["<question>", ...],\n'
    '    "requirements": [{"id": "R1", "text": "<one requirement of the request>", '
    '"source_quote": "<its words in the request>", "status": "covered" | "existing" | '
    '"out_of_scope", "covered_by": [1, 2], "reason": "<why, when existing or out_of_scope>"}]\n'
    "  }\n"
    "}"
)
_RELATION_ANCHOR: Final = '"extends" | "replaces" | "conflicts" | "none"'
_RELATION_V6: Final = '"extends" | "replaces" | "conflicts" | "exists" | "none"'


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"pm-v5 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


def render_system_prompt() -> str:
    """Return the PM Agent's version-6 system prompt text."""
    text = _render_v5()
    text = _replace_once(text, _RULE_ANCHOR, _RULES_13_14)
    text = _replace_once(text, _SKELETON_ANCHOR, _SKELETON_V6)
    return _replace_once(text, _RELATION_ANCHOR, _RELATION_V6)
