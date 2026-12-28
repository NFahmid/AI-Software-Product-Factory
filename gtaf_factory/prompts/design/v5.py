"""Design Agent prompt, version 5.

v4's text plus rules for the **project style guide** the Design Agent is now given next to the
project context (the design system of the target repository: tokens, components to reuse, layout
patterns, interaction, responsive and accessibility rules, do and do not).

Why: a design that describes a new screen in its own words ("a link back to the home page") leaves
every visual decision to the Engineer, who, not knowing the product's palette, components and layout
conventions, falls back on defaults, and the result looks like an outsider. v5 makes the design name
the existing components and tokens each visible element is built from, so the look is decided by
the project, not guessed.

The output contract is unchanged. v4 stays importable so stored ``design-v4`` artefacts keep tracing
to their exact text.
"""

from typing import Final

from gtaf_factory.prompts.design.v4 import render_system_prompt as _render_v4

PROMPT_VERSION: Final = "design-v5"

_ANCHOR: Final = "# Required sections\n"
_RULES: Final = """\
# Fitting the design to the product's look

You may be given a "Project style guide" message: the design system of the target repository, \
measured from its existing code (design tokens, components to reuse, layout patterns, interaction, \
responsive and accessibility rules, what the product never does). When it is present:

- Build every screen, element and state from the listed components and tokens. In "components", \
name the existing component to reuse and its path instead of describing a new one; describe as new \
only what the story really adds, and compose it from existing components and tokens.
- Never specify a colour, font, size, radius, shadow or spacing value of your own. Refer to the \
token by the name the guide uses, or to the existing component that carries it.
- Describe layout with the project's patterns (its page wrapper, container, grid and responsive \
behaviour), UI states and interactions with its interaction treatment (hover, focus, disabled, \
transitions), and accessibility with its rules and attributes.
- In each component's "implementation_requirements", say which existing component and which \
tokens the Engineer must use for each visible element, so no visual decision is left open.
- If the story needs something the guide has no component or token for, say so under \
"technical_constraints", and design it from the closest existing components and tokens. Do not \
introduce a new visual style, library or stylesheet.
- If the guide and the story conflict, keep to the story and state the conflict under \
"technical_constraints".

Without a style guide, specify visual details only as far as the story itself does.

"""


def render_system_prompt() -> str:
    """Return the Design Agent's version-5 system prompt text."""
    base = _render_v4()
    if base.count(_ANCHOR) != 1:
        raise RuntimeError("design-v4 changed: the anchor for the design-v5 rules is not unique")
    return base.replace(_ANCHOR, _RULES + _ANCHOR)
