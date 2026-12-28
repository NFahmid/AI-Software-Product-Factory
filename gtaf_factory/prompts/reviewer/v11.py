"""Reviewer Agent prompt, version 11: a missing test is no longer treated as a defect.

An audit of 25 past first reviews (each change was built and run) found that 47 of 57 blocking
findings asked for a test of behaviour that worked, 7 named a real defect, and the correction loop
removed the major defect in only 1 of 10 cases: the engineer wrote the requested tests and the
fault stayed. Version 9 plus:

* **Behaviour first.** The verdict on a criterion is about what the code does. A criterion whose
  code is right but has no test is "met" with a non-blocking test gap. A test gap blocks only for
  the change's main behaviour with no automated test at all, or for access, security or data loss.
  When the reviewer suspects the behaviour is wrong, it reports the suspected fault, not the test.
* **Claims about a library** must rest on something in the review request, or they do not block.
* **Faults that only show in a running page**: a checklist of the kinds the audit found.

Built from v9 by exact replacement (each anchor is asserted).
"""

import copy
import json
from typing import Any, Final

from gtaf_factory.prompts.reviewer import v9

PROMPT_VERSION: Final = "reviewer-v11"


def _example() -> dict[str, Any]:
    """The v9 example with the fault as the blocking finding and the missing test apart from it."""
    example: dict[str, Any] = copy.deepcopy(v9.EXAMPLE_OUTPUT)
    example["criteria_results"][0].update(
        evidence="reschedule() writes the selected date to the session; test_app.py:8 covers it.",
        evidence_refs=["app.py:12-20", "test_app.py:8-15"],
    )
    example["test_gaps"][0]["blocking"] = False
    example["summary"] = (
        "AC1 is met (app.py:12-20, test_app.py:8). AC2 is not met: past dates are accepted. CI "
        "passed (lint, test). One defect blocks. One missing test, not blocking."
    )
    return example


EXAMPLE_OUTPUT: Final = _example()


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_MET_ANCHOR: Final = (
    '- A "met" verdict needs two references: the production code that implements the criterion\n'
    '  ("path:line" inside the changed lines or the full file) and the test that demonstrates it (a\n'
    "  changed test file and line)."
)
_MET_V11: Final = (
    '- A "met" verdict is about behaviour. It needs a reference to the production code that\n'
    '  implements the criterion ("path:line" inside the changed lines or the full file), and, when\n'
    "  one exists, the test that demonstrates it (a changed test file and line)."
)
_NO_TEST_ANCHOR: Final = (
    'If no test demonstrates the criterion, the verdict is not "met"; report the\n'
    '  gap in "test_gaps".'
)
_NO_TEST_V11: Final = (
    "If no test demonstrates the criterion, follow the\n"
    "  code from the user's action to the result. When it does what the criterion says, the verdict\n"
    '  is "met" and the missing test is a separate entry in "test_gaps". When it does not, the\n'
    '  verdict is "not_met" and the fault is a blocking issue.'
)
_REQUIRED_TEST_ANCHOR: Final = "- a required test that is missing,\n"
_REQUIRED_TEST_V11: Final = (
    '- a missing test, only in the cases named under "Missing tests are not defects",\n'
)
_PLACE_ANCHOR: Final = 'A missing required test goes in "test_gaps" with "blocking": true.'
_PLACE_V11: Final = (
    'A missing test goes in "test_gaps", with "blocking" set by the rules below.\n\n'
    "Missing tests are not defects. Report them, but keep them apart from what is wrong:\n"
    '- "blocking": true only when (a) the main behaviour of the change has no automated test at\n'
    "  all, or (b) the untested behaviour is about access, security, or losing a user's data.\n"
    '  Everything else is "blocking": false.\n'
    "- Before you write a test gap, ask why you want the test. If you suspect the behaviour is\n"
    "  wrong, work it out from the code and report the suspected fault as an issue: what the user\n"
    "  does, what happens, what should happen. Do not ask for a test in its place: the engineer\n"
    "  would write a test that passes and leave the fault.\n"
    "- Never ask for a test that estimates layout, text width or timing by arithmetic. Such a test\n"
    "  proves nothing about the page.\n\n"
    "Claims about a library, framework, browser or tool. A blocking finding must not rest on how\n"
    "you remember one to behave (a default, an option that must be enabled, a missing variable).\n"
    "It blocks only when something in the review request shows it: the project's configuration, its\n"
    'code, a CI result. Otherwise put it in "non_blocking_issues" and start the description with\n'
    '"Not verified:".'
)
_BREAK_ANCHOR: Final = "- Try to break it."
_RUNNING_PAGE: Final = (
    "- Faults that only show when the page or app runs. Tests rarely catch these, so follow each\n"
    "  one that applies through the code in section 8 and the layout files around it:\n"
    "  * scrolling: which element really scrolls? A listener or a scroll call on the window does\n"
    "    nothing when an inner container scrolls. A highlight or a progress value must be right when\n"
    "    scrolling up and after a jump, not only when scrolling down;\n"
    "  * narrow screens: add up the fixed widths, gaps and padding of a full row (a top bar with a\n"
    "    new button) for a 360 px screen. What no longer fits is pushed off the screen;\n"
    "  * first paint: a saved choice (theme, text size) applied in an effect after loading shows\n"
    "    the default first;\n"
    "  * defaults: someone who never touches the new feature must see what they saw before, with no\n"
    "    empty counters, changed fonts or moved elements;\n"
    "  * moving between pages without a reload: state, scroll position and timers of the previous\n"
    "    page must not leak into the next one;\n"
    "  * touch and focus: an overlay that closes on blur can close before the tap on its item\n"
    "    counts; a control that must come first for the keyboard must still be first after the page\n"
    "    scrolls or focuses something by itself;\n"
    "  * a failed request: an error turned into an empty list hides the failure, and a site built\n"
    "    ahead of time can be published without its content;\n"
    "  * reach: from a normal start, can a user get to the new screen and create the thing it\n"
    "    shows? Does each new card, result or link open the right place?\n"
    "  * print and export: content inside a fixed-height or scrolling container is cut off;\n"
    "  * copied or shared links must be complete addresses.\n"
    "  A fault you can follow through the code is a blocking issue. State the steps. One you can\n"
    "  only suspect is a non-blocking issue that says what to look at on the running page.\n"
    "- Try to break it."
)

_SYSTEM_PROMPT: str = v9._SYSTEM_PROMPT
for _anchor, _new in (
    (_MET_ANCHOR, _MET_V11),
    (_NO_TEST_ANCHOR, _NO_TEST_V11),
    (_REQUIRED_TEST_ANCHOR, _REQUIRED_TEST_V11),
    (_PLACE_ANCHOR, _PLACE_V11),
    (_BREAK_ANCHOR, _RUNNING_PAGE),
):
    _SYSTEM_PROMPT = _replace_once(_SYSTEM_PROMPT, _anchor, _new)


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
