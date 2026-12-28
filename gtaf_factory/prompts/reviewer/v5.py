"""Reviewer Agent prompt, version 5.

Supersedes v4 (kept importable: stored reviews name the prompt version that produced them). v5 is v4
plus a check the Engineering Agent is now held to as well: the change has to look and read like the
rest of the project.

* **The style guide.** Section 7 now also carries the project style guide (the pinned profile's
  design system and code style: tokens, components to reuse, layout patterns, example files). The
  Reviewer compares the changed files with it and with their neighbours.
* **A narrow blocking bar for it.** Inconsistency is blocking only when a user-visible element
  ignores something the guide states plainly (a component to reuse, a token, a layout rule) and the
  finding names the element, the rule and what to use instead. A general feeling that something
  "looks different" never blocks, so the correction loop is not spent on taste. It is reported as a
  ``maintainability`` issue (the review schema is unchanged).

Everything else is v4, word for word: the untrusted-content rules, the evidence rules, the blocking
bar for functional findings, the incremental re-review rules and the output format. Built from v4
by exact replacement (each anchor is asserted).
"""

import json
from typing import Final

from gtaf_factory.prompts.reviewer import v4

PROMPT_VERSION: Final = "reviewer-v5"
EXAMPLE_OUTPUT = v4.EXAMPLE_OUTPUT

_BASE: Final = v4._SYSTEM_PROMPT


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_GIVEN: Final = "8. When available: the full text of the changed files after the change.\n"
_GIVEN_V5: Final = (
    _GIVEN
    + """\
9. When available, inside section 7: the project style guide, a generated description of how the
   product looks and how its code is written (design tokens, components to reuse, layout
   patterns, interaction and responsive rules, code style, and example files from the project).
"""
)

_CHECKS: Final = "- Maintainability issues: clarity, duplication, naming, structure.\n"
_CHECKS_V5: Final = (
    """\
- Consistency with the project (when the style guide is given): does the user-visible markup use
  the listed components and tokens, the project's layout and interaction conventions and its code
  style, or does it look like an outsider? Examples: a hard-coded colour, size or font where a
  token exists; a hand-rolled control where a component exists; a link or button left with the
  browser's default look on a page styled by the design system; a new styling method, stylesheet
  or library. Compare the changed files in section 8 with the guide and its example files.
  Report it as a "maintainability" issue.
"""
    + _CHECKS
)

_BLOCKING: Final = """\
Non-blocking: style and minor maintainability points that do not affect correctness, and design
details that conflict with the repository.
"""
_BLOCKING_V5: Final = """\
- a user-visible element that ignores a component, token or layout rule the style guide states
  plainly, so that it visibly looks unlike the rest of the product (see "Consistency with the
  project").
Non-blocking: formatting and minor maintainability points that affect neither correctness nor the
product's look, differences of taste that the style guide does not settle, and design details
that conflict with the repository.

A style blocker must name the exact element (file and place), the style-guide rule, component or
token it ignores, and what to use instead (in the suggested fix), with category "maintainability"
and severity "medium". A general impression that something "looks different" is never blocking.
"""

_SYSTEM_PROMPT: Final = _replace_once(
    _replace_once(
        _replace_once(_BASE, _GIVEN, _GIVEN_V5),
        _CHECKS,
        _CHECKS_V5,
    ),
    _BLOCKING,
    _BLOCKING_V5,
)


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
