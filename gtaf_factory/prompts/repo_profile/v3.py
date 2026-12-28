"""Repo Profile Agent prompt, version 3.

v2 told later agents what the repository *contains* and which contracts a change must keep. It said
nothing about how the product *looks* or how its code is *written*, so a correct change still came
out as an outsider: a "Back to home" link on a 404 page that used the browser's default blue
underline in a product built on a custom Tailwind palette, shared components and a fixed layout.

v3 is v2 plus a design system and a code style, read from the measured style evidence (utility
classes in use, components and who imports them, formatting habits, configuration) and from the
verbatim style files and example files. Everything v2 asks for is unchanged; the new keys are
``design_system`` (an object, or null for a repository with no UI) and ``code_style``. Each token
and component still has to be in the evidence: the output is checked against the files and
anything the files do not show is dropped. Built from v2 by exact replacement (each anchor is
asserted), so the v2 rules and output contract stay word for word.
"""

from typing import Final

from gtaf_factory.prompts.repo_profile import v2

PROMPT_VERSION: Final = "repo-profile-v3"

_BASE: Final = v2._SYSTEM_PROMPT


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_OBJECTIVE_ANCHOR: Final = "not a code dump. Keep it short and exact.\n"
_OBJECTIVE_V3: Final = (
    "not a code dump. Keep it short and exact.\n\n"
    "You also describe how the product looks and how its code is written, so that a later "
    "Engineer can add a screen or a component that is indistinguishable from the existing ones "
    "and a Reviewer can tell when it is not: the same colours, type, spacing, components, "
    "layout, file naming, imports and formatting, as if the same developer had written it. "
    "That description is a design system and a code style, built only from the style evidence.\n"
)

_SIZE_ANCHOR: Final = "# Size limits\n"
_STYLE_SECTION: Final = """\
# Design system and code style - read carefully

The input may contain "Style evidence" (measured by reading the UI code: how often each utility \
class is used by kind, how often each responsive prefix and interaction state appears, which \
components exist, how many files import each and which props they take, formatting and naming \
habits, tool settings, import aliases), "Style source file" blocks (the style configuration and \
global stylesheet, verbatim) and "Example file written in this project" blocks (representative \
components and pages, verbatim). Use them, and only them, for "design_system" and "code_style".

1. Counts are facts. A class used many times is a convention; one used once is an accident, do \
not make a rule of it. Prefer what is used most and say how often where it helps.
2. "tokens" are the named design decisions: colours, font families and sizes, spacing steps, \
border radii, shadows, breakpoints. "name" is exactly how the code writes it (for example \
`primary-6`, `--radius`, `rounded-lg`), "value" is the value from the configuration (a hex \
colour, a size) or the class that carries it, "usage" says where it is used and for what. Every \
token must have its name or value in an "evidence_paths" file. Never invent a colour, a class \
name or a value.
3. "components" are the reusable pieces the UI is built from (buttons, layouts, cards, headers, \
form fields). "path" is exactly as listed in the components evidence, "props" as listed, "usage" \
one line copied from how an example file uses it. Put the most imported first. A new element must \
use these instead of new markup, so list every primitive and layout wrapper.
4. "layout_patterns": how pages and sections are structured in the examples: the wrapper \
component, container width, padding and centring classes, grids, how headings are styled.
5. "interaction_states", "responsive_rules", "accessibility_rules", "asset_rules": only what the \
examples and counts show (hover, focus and disabled treatment and the transition classes used; \
which breakpoint prefixes are used and what they change; aria attributes, semantic elements, \
alt-text handling; icon library, image component, fonts).
6. "rules": 6 to 15 short imperative statements ("Always ...") that a new screen or element must \
follow to look native here, each backed by the evidence (for example "Always wrap a page in the \
Layout component from @/components/layout"). "avoid": "Never ..." statements, only where the \
evidence supports them (for example the code never styles with raw colour values because every \
colour is a token).
7. "code_style" describes how the code is written: formatting (from the tool settings and \
measured habits), naming of files, components and variables, imports and aliases, component \
patterns (function style, export style, props, hooks, composition), data and state handling, \
error handling, comments and documentation, and what to avoid. Statements come from the \
evidence, not from general good practice.
8. If the repository has no UI (no UI files and no style configuration) set "design_system" to \
null. If something is not settled by the evidence, leave that list empty: a short, exact guide \
beats a long, guessed one.
9. Write for an engineer who will copy it: name concrete classes, tokens, components and paths; \
no adjectives such as "clean" or "modern".

"""

_LIMITS_ANCHOR: Final = (
    "12 constraints, 12 error conventions, 12 non-goals, 8 testing notes. Each description is one "
    "or two sentences.\n"
)
_LIMITS_V3: Final = (
    "12 constraints, 12 error conventions, 12 non-goals, 8 testing notes, 60 design tokens, 30 "
    "components, 15 rules, 15 avoid statements and 12 entries in every other design-system or "
    "code-style list. Each description is one or two sentences.\n"
)

_FORMAT_ANCHOR: Final = """\
  "testing": ["<how tests are written and run>"]
}
```
"""
_FORMAT_V3: Final = """\
  "testing": ["<how tests are written and run>"],
  "design_system": null | {
    "styling_approach": "<how styling is done: library, config file, primitives>",
    "tokens": [
      {"category": "color" | "typography" | "spacing" | "radius" | "shadow" | "breakpoint"
                   | "other",
       "name": "<as written in the code>", "value": "<value or the class that carries it>",
       "usage": "<where and for what>", "evidence_paths": ["<path>"]}
    ],
    "layout_patterns": ["<page / section structure>"],
    "components": [
      {"name": "<component>", "path": "<path as listed>", "purpose": "<what it is for>",
       "props": ["<prop>"], "usage": "<one line from an example file>"}
    ],
    "interaction_states": ["<hover / focus / disabled / transition treatment>"],
    "responsive_rules": ["<breakpoint prefixes used and what they change>"],
    "accessibility_rules": ["<what the code does for accessibility>"],
    "asset_rules": ["<icons, images, fonts>"],
    "rules": ["Always <rule a new screen must follow>"],
    "avoid": ["Never <what the code visibly avoids>"]
  },
  "code_style": null | {
    "formatting": ["<formatting rule or measured habit>"],
    "naming": ["<naming of files, components, variables>"],
    "imports": ["<aliases, ordering, grouping>"],
    "component_patterns": ["<function style, exports, props, hooks, composition>"],
    "data_and_state": ["<how data is fetched and state is held>"],
    "error_handling": ["<how errors are handled in code and UI>"],
    "comments_and_docs": ["<comment and documentation habits>"],
    "avoid": ["<what the code avoids>"]
  }
}
```
"""

_LISTS_ANCHOR: Final = (
    'Every list must be a JSON array, even if empty. Do not add "unverified" or any other key.\n'
)
_LISTS_V3: Final = (
    'Every list must be a JSON array, even if empty. "design_system" and "code_style" are objects '
    '(with every key present) or null. Do not add "unverified" or any other key.\n'
)

_SYSTEM_PROMPT: Final = _replace_once(
    _replace_once(
        _replace_once(
            _replace_once(
                _replace_once(_BASE, _OBJECTIVE_ANCHOR, _OBJECTIVE_V3),
                _SIZE_ANCHOR,
                _STYLE_SECTION + _SIZE_ANCHOR,
            ),
            _LIMITS_ANCHOR,
            _LIMITS_V3,
        ),
        _FORMAT_ANCHOR,
        _FORMAT_V3,
    ),
    _LISTS_ANCHOR,
    _LISTS_V3,
)


def render_system_prompt() -> str:
    """Return the Repo Profile Agent's version-3 system prompt text."""
    return _SYSTEM_PROMPT
