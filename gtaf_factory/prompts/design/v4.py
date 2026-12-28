"""Design Agent prompt, version 4.

v3's text plus the shared order of authority (``gtaf_factory.prompts.common.project_rules``) and rules for the
project context the Design Agent is now given (its slice of the profile pinned at onboarding).

Why: in workflow f36cadcc the v3 design, written without seeing the repository, used string ids
("abc-123") for sessions whose ids are integers, and added a concurrent-deletion edge case for a
tool whose README says it has no concurrent access. The Reviewer then enforced both against
correct code for two extra rounds. v4 makes the design fit the repository: identifiers, error
conventions and test data come from the project context; edge cases stay within its stated limits;
anything the context does not settle is an assumption, not a requirement.

The output contract is unchanged. v3 stays importable so stored ``design-v3`` artefacts keep
tracing to their exact text.
"""

from typing import Final

from gtaf_factory.prompts.common.project_rules import AUTHORITY_RULES
from gtaf_factory.prompts.design.v3 import render_system_prompt as _render_v3

PROMPT_VERSION: Final = "design-v4"

_ANCHOR: Final = "# Required sections\n"
_RULES: Final = (
    AUTHORITY_RULES
    + """
# Fitting the design to the repository

You may be given a "Project context" message: the part of a generated profile of the target
repository that a design needs (its domain model, interfaces, error conventions, constraints,
non-goals and conventions). When it is present:

- Use the repository's identifiers and data as they are: the identifier types and formats of the
  domain model, the existing command / route names, arguments and output style. Test scenarios
  use realistic values of those types (an integer id where ids are integers), never made-up
  formats.
- Use the repository's error conventions (exit codes, status codes, where messages go) for every
  error case. Do not introduce a new convention unless the story requires one.
- Keep edge cases within the repository's constraints and non-goals: do not add handling for a
  situation the repository says cannot happen or does not support (for example concurrent access
  in a single-user tool) unless the story explicitly asks for it.
- What neither the story nor the project context settles is an assumption: write it under
  "assumptions" or "limitations", never as a requirement or a test expectation.
- Never contradict the project context silently. If the story seems to need something that
  conflicts with it, keep to the story and the repository and state the conflict under
  "assumptions".

Without a project context, apply the same rules to what the story itself says.

"""
)


def render_system_prompt() -> str:
    """Return the Design Agent's version-4 system prompt text."""
    base = _render_v3()
    if base.count(_ANCHOR) != 1:
        raise RuntimeError("design-v3 changed: the anchor for the design-v4 rules is not unique")
    return base.replace(_ANCHOR, _RULES + _ANCHOR)
