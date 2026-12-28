"""Reviewer Agent prompt, version 7.

The audit of six of the factory's Flutter merge requests found the v6 Reviewer passing changes that:

* marked criteria "met" on a bare CI check name or a test that did not exist;
* removed existing behaviour the story never mentioned (one lost the Timeline navigation);
* held for one value of an app-wide scope but not another (a bookmark from another book);
* contradicted a measured repository fact (one treated the integer ``Event.year`` as a string).

v7 adds, without changing the rest:

* **Section 10** in "What you are given": what the change puts at risk, computed by the factory
  (impact, checklist, declared and preserved behaviour, behaviour the diff removes).
* **Evidence**: a "met" verdict needs an implementation reference and a test reference; a CI check
  name alone is not evidence for a specific criterion.
* **An adversarial pass**: what did this remove, does it hold for every scope value, does it
  survive the app being killed or the request failing.
* **Facts outrank claims**: a contradiction with a profile fact id (``fld:``, ``inv:``, ``fmt:``,
  ``ep:``, ``term:``) is concrete and blocking.

Built from v6 by exact replacement (each anchor is asserted).
"""

import json
from typing import Final

from gtaf_factory.prompts.reviewer import v6

PROMPT_VERSION: Final = "reviewer-v7"
EXAMPLE_OUTPUT = v6.EXAMPLE_OUTPUT

_BASE: Final = v6._SYSTEM_PROMPT


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_GIVEN: Final = """\
10. When available, section 9: reference files, the existing pages and components the change
    should look like (the design names them under "ui_consistency").
"""
_GIVEN_V7: Final = (
    _GIVEN
    + """\
11. When available, section 10: what the change puts at risk, computed by the factory from the
    code: where the code uses what the story touches (impact), a checklist for this kind of
    change, the behaviour the story declares it changes and the behaviour it must keep, and the
    behaviour the diff removes (deleted tests, navigation, handlers, routes).
"""
)

_EVIDENCE: Final = """\
  the name of a CI check from section 4. A "met" verdict needs at least one reference. Only name
  files and checks that exist in the review request; anything else is rejected.
"""
_EVIDENCE_V7: Final = """\
  the name of a CI check from section 4. A "met" verdict needs at least one reference. Only name
  files and checks that exist in the review request; anything else is rejected.
- A "met" verdict needs two references: the production code that implements the criterion
  ("path:line" inside the changed lines or the full file) and the test that demonstrates it (a
  changed test file and line). A CI check name alone ("test", "analyze") says the suite passed,
  not that this criterion is covered: it is never enough on its own. A line number must exist in
  the file you cite. If no test demonstrates the criterion, the verdict is not "met"; report the
  gap in "test_gaps".
- Check that the test would fail without the change: a test that only exercises values made up
  for the test, or asserts what the old code already did, does not demonstrate a new behaviour.
"""

_ADVERSARIAL_ANCHOR: Final = """\
- Maintainability issues: clarity, duplication, naming, structure.
"""
_ADVERSARIAL_V7: Final = """\
- Maintainability issues: clarity, duplication, naming, structure.
- An adversarial pass (use section 10 and the project context in section 7):
  * What existing behaviour did this change remove or alter? Every item under "Behaviour the diff
    removes" that the story does not declare in its behaviour changes is a functional defect.
    Every place listed under the impact that uses something the change altered must still work.
  * Does it hold for every value of the app's scopes ("inv:scope:..." in the project context:
    the selected book, account, tenant, locale)? A query, list or link that ignores a scope the
    rest of the code respects is a functional defect.
  * Does it survive the app being killed, backgrounded or restarted, a slow or failed call, an
    empty list, and a second tap? Data written only on dispose, an unawaited write, a spinner with
    no end, or an error caught and ignored are functional defects.
  * Does it respect the settings the rest of the code reads ("inv:setting:...")?
  * Work through each item of the checklist in section 10.
- Facts outrank claims: the project context (section 7) lists measured facts with ids ("fld:",
  "fmt:", "inv:", "ep:", "term:"). A change that contradicts one (another type for a field,
  bypassing the formatter the field is shown through, ignoring a scope or setting, reusing a
  term that already means something else) is concrete: name the fact id in the issue. It is
  blocking when it changes what a user sees or keeps.
"""


_SYSTEM_PROMPT: Final = _replace_once(
    _replace_once(
        _replace_once(_BASE, _GIVEN, _GIVEN_V7),
        _EVIDENCE,
        _EVIDENCE_V7,
    ),
    _ADVERSARIAL_ANCHOR,
    _ADVERSARIAL_V7,
)


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
