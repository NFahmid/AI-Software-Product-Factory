"""Repo Profile Agent prompt, version 4.

v3 asked the model to *describe* the design system from class counts and a few verbatim files. It
had to infer the tokens from a JavaScript config it could not run, and it could not tell that a
token such as ``primary: 'hsl(var(--primary))'`` points at a CSS variable the project never
declares (so the class renders nothing). Its description of "what an element looks like here" came
from four example files.

v4 is given what is now measured without a model (``StyleFacts`` v4): the tokens the configuration
defines, each with how often it is used and whether it is broken; recipes (the class strings each
kind of element carries, counted); the page shell every page is wrapped in; what wraps what; raw
HTML controls against the components that replace them; real component call sites; and design
documents written by the project's people. The model's job narrows to naming the conventions those
numbers show, citing them, and never contradicting them. Everything v3 asks for is unchanged, and so
is the output contract. Built from v3 by exact replacement (each anchor is asserted).
"""

from typing import Final

from gtaf_factory.prompts.repo_profile import v3

PROMPT_VERSION: Final = "repo-profile-v4"

_BASE: Final = v3._SYSTEM_PROMPT


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    assert text.count(anchor) == 1, f"prompt anchor not found exactly once: {anchor[:50]!r}"
    return text.replace(anchor, replacement)


_RULE_ONE: Final = (
    "1. Counts are facts. A class used many times is a convention; one used once is an "
    "accident, do not make a rule of it. Prefer what is used most and say how often where it "
    "helps.\n"
)
_RULE_ONE_V4: Final = (
    _RULE_ONE
    + """\
1a. The style evidence may also hold measurements that settle questions outright; never \
contradict them:
   - "tokens_defined_in_configuration": every token the configuration defines, with "used" (how \
many class uses draw on it). A token marked "broken" points at a CSS variable no stylesheet \
declares: its classes render as nothing. Never present a broken token as part of the palette or \
scale; name it under "avoid" ("Never use rounded-lg: --radius is never declared, it renders \
square") unless the code relies on it on purpose.
   - "page_shell": the component (or element) pages are wrapped in, and in how many of them. When \
most pages use one, make it a rule ("Always wrap a page in Layout from components/layout.jsx").
   - "element_recipes": the class strings each kind of element (h1, p, Link, button, the first \
container inside a page, each project component) carries, counted, with a place each is written. \
Base "layout_patterns", headings, links and controls on these exact strings.
   - "compositions": what wraps what (Link > Button). A link that looks like a button is built \
the way the code builds it.
   - "raw_elements_vs_components": raw <button>/<a>/<img> against the component that replaces \
them. Where the component wins, make it a rule.
   - "component_call_sites": real usages, verbatim. Copy one into a component's "usage".
   - "escape_hatches": arbitrary values, literal colours and inline styles. If they are rare or \
absent, say "Never ..." for them.
   Every "tokens" entry must be one of the defined tokens (its "name" as defined, e.g. \
`primary-6`) or a class the evidence shows in use; tokens that are not broken and are used most \
come first.
1b. A "Design document written by the project's people" block outranks every measurement: its \
rules go first in "rules" and "avoid", in its own words, and nothing you write may contradict it.
"""
)

_SYSTEM_PROMPT: Final = _replace_once(_BASE, _RULE_ONE, _RULE_ONE_V4)


def render_system_prompt() -> str:
    """Return the Repo Profile Agent's version-4 system prompt text."""
    return _SYSTEM_PROMPT
