"""Design Agent prompt, version 8.

v7 plus the story's requirements (see ``gtaf_factory.prompts.pm.v6``). The story now carries ``requirements``:
the user's request split into the things it asks for, each ``covered``, ``existing`` or
``out_of_scope``. The phone test of the factory's last six merge requests found a design built on a
story that had silently dropped part of the request, and designs that built a second copy of
something the code already had (Previous/Next buttons). v8 adds one section:

* build the design for every ``covered`` requirement (the scenarios check them through the
  acceptance criteria they point at);
* a requirement marked ``existing`` is already in the code: change that component as the story
  says, never add a parallel one, and keep every place that uses it working;
* an ``out_of_scope`` requirement is not designed (the person approving the story saw it).

Built from v7 by exact replacement (each anchor is asserted).
"""

from typing import Final

from gtaf_factory.prompts.design.v7 import render_system_prompt as _render_v7

PROMPT_VERSION: Final = "design-v8"

_SECTION_ANCHOR: Final = "# Data contracts and testable scenarios"
_REQUIREMENT_RULES: Final = """\
# The story's requirements

When the user story has "requirements" (the user's request split into parts, each with a status),
build the design on them:

- "covered": design it. Every such requirement needs components, behaviour and at least one test
  scenario, and each scenario's acceptance_criteria_ref is one of the story's acceptance criteria.
- "existing": the code already does it (the requirement's reason says where). Change that
  component as the story says. Never add a second component that does the same thing, and keep
  every screen that already uses it working: list those screens and add a scenario for each.
- "out_of_scope": do not design it. The person approving the story saw that it is left out.
- If the story and its requirements disagree, put the question in "limitations" instead of
  guessing.

"""


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"design-v7 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


def render_system_prompt() -> str:
    """Return the Design Agent's version-8 system prompt text."""
    return _replace_once(_render_v7(), _SECTION_ANCHOR, _REQUIREMENT_RULES + _SECTION_ANCHOR)
