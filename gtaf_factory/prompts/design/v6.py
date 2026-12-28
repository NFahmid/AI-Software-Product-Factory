"""Design Agent prompt, version 6.

v5 told the model to build every element from the style guide's components and tokens, in prose,
inside each component's "implementation_requirements". Nothing could check it: a design could name
a component that does not exist or a class the project never uses, and the Engineer copied it.

v6 adds a structured ``ui_consistency`` section (content ``design-v2``): the existing files the new
UI is built like, and for every visible element the existing component or measured recipe that
builds it, its classes and tokens and an existing element built the same way; plus every new
component, dependency and deviation with a reason. The section is validated against the pinned
repository profile (unknown paths, classes the project neither uses nor defines, broken tokens are
returned as errors to fix), and the Engineer's change is checked against it again.

The model is also given "Reference files": the existing pages and components closest to the story.

Built from v5 by exact replacement (each anchor is asserted); v5 stays importable so stored
``design-v5`` artefacts keep tracing to their exact text.
"""

from typing import Final

from gtaf_factory.prompts.design.v5 import render_system_prompt as _render_v5

PROMPT_VERSION: Final = "design-v6"


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"design-v5 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


_SECTIONS_ANCHOR: Final = "# Required sections\n"
_UI_RULES: Final = """\
# The ui_consistency section

When the project style guide is given, the design MUST include "ui_consistency" (see the output \
format). It is checked against the repository: every path, class and token in it must exist there, \
and a wrong one is sent back to you. You may also be given "Reference files": the existing pages \
and components closest to this story, verbatim.

- "reference_files": 2 to 5 existing files the new UI is built like (start from the reference \
files you are given), each with what to take from it ("page shell and container", "how a link is \
built as a button").
- "element_specs": one entry per visible element the story adds or changes (headings, text, \
links, buttons, inputs, images, containers). "build_with" is the path of the existing component \
that renders it (as the style guide lists it), or "recipe:<element>" to style it with a measured \
recipe from the style guide (for example "recipe:h1", "recipe:page-container"), or \
"new:<Name>" for a component declared under "new_components". "classes" are copied from that \
recipe, component call site or reference file: only classes the style guide shows in use or \
lists as tokens, never one marked BROKEN. "reference" is "path:line" of an existing element built \
the same way.
- When pages are wrapped in a shell (the style guide's page structure), a new or changed page has \
an element spec for that shell ("build_with" its path).
- "components_reused": every existing component the design uses, with its exact path.
- "new_components", "new_dependencies", "deviations": only when the story cannot be built \
otherwise, each with its reason. Normally all three are empty.
- "design_system_reference": leave both values as empty strings; the system fills them.

Without a style guide, set "ui_consistency" to null.

"""

_FORMAT_ANCHOR: Final = """\
  "limitations": ["<limitation or open question>", ...]
}"""
_FORMAT_V6: Final = """\
  "limitations": ["<limitation or open question>", ...],
  "ui_consistency": null | {
    "design_system_reference": {"profile_id": "", "commit_sha": ""},
    "reference_files": [{"path": "<existing file>", "why": "<what to take from it>"}],
    "element_specs": [
      {
        "element": "<visible element>",
        "screen": "<screen or component it belongs to>",
        "build_with": "<component path> | recipe:<element> | new:<Name>",
        "classes": ["<class the project uses>", ...],
        "tokens": ["<token as defined>", ...],
        "reference": "<path:line of an element built the same way>"
      }
    ],
    "components_reused": [{"name": "<Component>", "path": "<its path>"}],
    "new_components": [
      {"name": "<Name>", "justification": "<why no existing one serves>",
       "composed_from": ["<existing component or recipe>", ...]}
    ],
    "new_dependencies": ["<package>", ...],
    "deviations": [{"rule": "<style rule not followed>", "justification": "<why>"}]
  }
}"""

_VERSION_SAMPLE: Final = '"schema_version": "design-v1",'
_VERSION_RULE: Final = '- "schema_version" MUST be exactly "design-v1".'


def render_system_prompt() -> str:
    """Return the Design Agent's version-6 system prompt text."""
    text = _render_v5()
    text = _replace_once(text, _SECTIONS_ANCHOR, _UI_RULES + _SECTIONS_ANCHOR)
    text = _replace_once(text, _FORMAT_ANCHOR, _FORMAT_V6)
    text = _replace_once(text, _VERSION_SAMPLE, '"schema_version": "design-v2",')
    return _replace_once(text, _VERSION_RULE, '- "schema_version" MUST be exactly "design-v2".')
