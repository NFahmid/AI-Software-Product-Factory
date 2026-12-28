"""Reviewer Agent prompt, version 6.

v5 asked the Reviewer to judge "does it look like the rest of the project" from a style guide
alone. Much of that judgement is now made by code before the review runs: the UI consistency check
(``gtaf_factory.factory_common.ui_check``) rejects classes the project never uses, broken tokens, raw controls
where a component exists, pages without the shell, new dependencies and duplicate components, and
its findings are in the CI results. v6 gives the Reviewer what code cannot judge, and the material
to judge it with:

* **Reference files** (section 9): the existing pages and components the change should look like
  (the design's choice). The Reviewer compares the changed markup with them, element by element.
* **The design's ``ui_consistency``** (in section 3): which component, recipe and classes build each
  visible element. A visible element built differently, without a stated deviation, is a design
  deviation.
* **The UI findings** (in section 4): not repeated as review issues; advisory ones are weighed.

Same narrow blocking bar as v5 for taste. Everything else is v5, word for word; built from v5 by
exact replacement (each anchor is asserted).
"""

import json
from typing import Final

from gtaf_factory.prompts.reviewer import v5

PROMPT_VERSION: Final = "reviewer-v6"
EXAMPLE_OUTPUT = v5.EXAMPLE_OUTPUT

_BASE: Final = v5._SYSTEM_PROMPT


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_GIVEN: Final = """\
9. When available, inside section 7: the project style guide, a generated description of how the
   product looks and how its code is written (design tokens, components to reuse, layout
   patterns, interaction and responsive rules, code style, and example files from the project).
"""
_GIVEN_V6: Final = (
    _GIVEN
    + """\
10. When available, section 9: reference files, the existing pages and components the change
    should look like (the design names them under "ui_consistency").
"""
)

_CHECKS: Final = """\
  Report it as a "maintainability" issue.
"""
_CHECKS_V6: Final = """\
  Report it as a "maintainability" issue.
  The CI results (section 4) may list "UI consistency findings": a deterministic check already
  judged class names, tokens, raw controls, the page shell, new dependencies and duplicate
  components. Do not repeat those as issues. Spend your judgement on what it cannot see: compare
  each changed visible element with the same kind of element in the reference files (section 9)
  and with the design's "ui_consistency.element_specs": the same component, the same class
  string, the same structure (wrapper, container, heading level, how a link or button is built),
  the same states (hover, focus, disabled, empty, error). An element the design specifies that is
  built differently, with no deviation stated in the design, is a "design_deviation". Advisory
  UI findings that leave a visible difference may be raised as issues under the rules below.
"""


_SYSTEM_PROMPT: Final = _replace_once(
    _replace_once(_BASE, _GIVEN, _GIVEN_V6),
    _CHECKS,
    _CHECKS_V6,
)


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
