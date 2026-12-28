"""Reviewer Agent prompt, version 8.

Version 7 plus one rule, from the phone test of the factory's last six merge requests: a user asked
for a bookmark-style note box *and* a "My notes" screen, the story silently kept only the box, and
the reviewer (judging the code against the story) passed it. The reviewer now also sees the user's
original request in full (section 1, no longer a 400-character reference) and the requirements the
story derived from it with the status each was given (section 2). Rule: the change is judged against
the request, not only against the story's acceptance criteria.

* a requirement the story marks ``covered`` must be delivered (its acceptance criteria are
  verified as before);
* a part of the original request that appears in no requirement, or that is ``out_of_scope`` with
  no sound reason, is a blocking issue: the story lost something the user asked for;
* a requirement marked ``existing`` must still work after the change (the code already did it, so
  the change must not break or duplicate it).

Built from v7 by exact replacement (each anchor is asserted).
"""

import json
from typing import Final

from gtaf_factory.prompts.reviewer import v7

PROMPT_VERSION: Final = "reviewer-v8"
EXAMPLE_OUTPUT = v7.EXAMPLE_OUTPUT

_BASE: Final = v7._SYSTEM_PROMPT


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_PROBLEM_ANCHOR: Final = "1. The original problem (a reference and a short summary).\n"
_PROBLEM_V8: Final = "1. The user's original request, in full (what they actually asked for).\n"
_STORY_ANCHOR: Final = "2. The user story and its acceptance criteria, numbered AC1, AC2, ... .\n"
_STORY_V8: Final = (
    "2. The user story and its acceptance criteria, numbered AC1, AC2, ... , and when present the "
    "requirements the story derived from the request (R1, R2, ...), each with its status: covered "
    "(by which acceptance criteria), existing (already in the code) or out_of_scope (with the "
    "reason).\n"
)
_FACTS_ANCHOR: Final = "  blocking when it changes what a user sees or keeps.\n"
_REQUEST_RULES: Final = (
    "  blocking when it changes what a user sees or keeps.\n"
    "- The request outranks the story. Read section 1 (the user's own words) next to the "
    "requirements in section 2:\n"
    "  * every separate thing the request asks for must be a requirement. A screen, control, rule "
    "or behaviour the request names that is in no requirement means the story lost it: that is a "
    "blocking issue (say what the user asked for and that no requirement covers it), even if "
    "every acceptance criterion is met;\n"
    "  * a requirement marked out_of_scope is a decision the person approving the story saw. It "
    "is a blocking issue only when the reason does not hold (the request plainly asked for it "
    "and nothing explains leaving it out); otherwise mention it as a non-blocking note;\n"
    "  * a requirement marked existing means the code already did it: check the change did not "
    "break it, remove it or build a second copy.\n"
)

_SYSTEM_PROMPT: Final = _replace_once(
    _replace_once(
        _replace_once(_BASE, _PROBLEM_ANCHOR, _PROBLEM_V8),
        _STORY_ANCHOR,
        _STORY_V8,
    ),
    _FACTS_ANCHOR,
    _REQUEST_RULES,
)


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
