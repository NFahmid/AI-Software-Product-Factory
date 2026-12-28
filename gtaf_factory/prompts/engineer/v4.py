"""Engineering task template, version 4.

v3 plus the project's **style guide**: how the product looks and how its code is written, taken from
the profile pinned at onboarding (``gtaf_factory.agents.common.style_guide``). Section 8 now starts with it,
under its own size budget, and section 6 gains the rules that make the change look native.

Why: a story as small as "add a way back to the home page on the 404 page" was implemented
correctly and still looked like an outsider: the link used the browser's default blue underline in a
product built on a custom Tailwind palette, a shared Button component and a fixed layout, because
the agent was given what the repository contains but nothing about how it is styled. v4 tells the
agent to reuse the project's components, use only its tokens, copy the structure of its example
files and follow its code style, and to look at the nearest existing file when the guide is silent.

Everything else is v3, unchanged; changing any text here must bump ``TEMPLATE_VERSION``.
"""

from typing import Final

from gtaf_factory.prompts.engineer.v2 import (
    ACCEPTANCE_INTRO,
    FEEDBACK_HEADER,
    FEEDBACK_INTRO,
    FENCE_BEGIN,
    FENCE_END,
    NO_MATERIAL,
    RULES,
    RULES_FEEDBACK,
    RULES_NO_VALIDATION,
    RULES_VALIDATION,
    SECTIONS,
    TASK,
    TITLE,
    UNTRUSTED_NOTICE,
)
from gtaf_factory.prompts.engineer.v3 import (
    BRANCH_DIFF_HEADING,
    PROJECT_CONTEXT_HEADING,
    RULES_BRANCH,
)
from gtaf_factory.prompts.engineer.v3 import RULES_PROJECT as _RULES_PROJECT_V3

TEMPLATE_VERSION: Final = "engineer-task-v4"

RULES_PROJECT: Final = _RULES_PROJECT_V3

STYLE_GUIDE_HEADING: Final = (
    "### Project style guide (pinned profile; generated from the existing code, may be incomplete)"
)

RULES_STYLE: Final = (
    "- Section 8 begins with the project style guide: how this product looks and how its code is "
    "written. Your change must look and read as if the developer who wrote the rest of the "
    "project had written it, not like an add-on. In practice:\n"
    "  - Reuse before you build. Use the listed components, imported the way the project imports "
    "them, instead of writing new markup for a button, link, card, page wrapper or layout. "
    "Never leave a control with the browser's default look when the project has a component or "
    "classes for it.\n"
    "  - Use only the project's design tokens (its colour, type, spacing, radius and shadow "
    "classes or variables). Do not introduce a hard-coded colour, font, size or radius, and do "
    "not add a new library, stylesheet or styling method.\n"
    "  - Copy the structure of the example files: the same wrapper or layout component, the same "
    "container and spacing classes, the same responsive prefixes, the same hover, focus and "
    "disabled treatment, the same icon and image handling.\n"
    "  - Follow the code style: file and symbol naming, export and function style, import "
    "aliases and order, formatting, comments.\n"
    "  - When the guide is silent on something, find the closest existing file (search the "
    "repository), read it, and mimic it. Do not guess a look.\n"
    "  - Where the guide and the actual files disagree, the files win. The acceptance criteria "
    "still come first: style never replaces a requirement."
)

__all__ = [
    "ACCEPTANCE_INTRO",
    "BRANCH_DIFF_HEADING",
    "FEEDBACK_HEADER",
    "FEEDBACK_INTRO",
    "FENCE_BEGIN",
    "FENCE_END",
    "NO_MATERIAL",
    "PROJECT_CONTEXT_HEADING",
    "RULES",
    "RULES_BRANCH",
    "RULES_FEEDBACK",
    "RULES_NO_VALIDATION",
    "RULES_PROJECT",
    "RULES_STYLE",
    "RULES_VALIDATION",
    "SECTIONS",
    "STYLE_GUIDE_HEADING",
    "TASK",
    "TEMPLATE_VERSION",
    "TITLE",
    "UNTRUSTED_NOTICE",
]
