"""Design Agent prompt, version 11: version 10 for a story whose request came with files.

The same attachment section version 9 adds to version 6, added to version 10, so a request with
files keeps the rules about instructions inside the input.
"""

from typing import Final

from gtaf_factory.prompts.design.v9 import _ATTACHMENT_RULES
from gtaf_factory.prompts.design.v10 import render_system_prompt as _render_v10

PROMPT_VERSION: Final = "design-v11"


def render_system_prompt() -> str:
    """Return the Design Agent's version-11 system prompt text."""
    return _render_v10() + _ATTACHMENT_RULES
