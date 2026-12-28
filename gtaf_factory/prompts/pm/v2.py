"""Product Manager Agent prompt, version 2.

Version 1 plus one evidence rule. A real run showed the PM Agent, which never sees the
code, writing "null continues to return an empty string (existing behavior)" in an acceptance
criterion when the input never said what the current code returns. Rule 6 forbids describing the
existing system's behaviour beyond what the input states. Everything else is version 1's text,
which stays importable unchanged so ``Artefact.prompt_version == "pm-v1"`` keeps tracing to it.
"""

from typing import Final

from gtaf_factory.prompts.pm.v1 import render_system_prompt as _render_v1

PROMPT_VERSION: Final = "pm-v2"

_ANCHOR: Final = "and must never be phrased as if it were a fact.\n"
_RULE_6: Final = (
    "6. Do not describe how the existing system or code behaves today unless the input states it. "
    "When a criterion must keep today's behaviour, say that it is unchanged, without naming a "
    "return value, message or output that the input did not give you; a value you cannot see in "
    "the input is an assumption, not a fact.\n"
)


def render_system_prompt() -> str:
    """Return the PM Agent's version-2 system prompt text."""
    base = _render_v1()
    if base.count(_ANCHOR) != 1:
        raise RuntimeError("pm-v1 changed: the anchor for the pm-v2 rule is no longer unique")
    return base.replace(_ANCHOR, _ANCHOR + _RULE_6)
