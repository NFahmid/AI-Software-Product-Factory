"""Product Manager Agent prompt, version 11: version 10 for a request that came with files.

The same attachment section version 9 adds to version 8, added to version 10, so a request with
files keeps the rules about instructions inside the request.
"""

from typing import Final

from gtaf_factory.prompts.pm.v9 import _ATTACHMENT_RULES
from gtaf_factory.prompts.pm.v10 import render_system_prompt as _render_v10

PROMPT_VERSION: Final = "pm-v11"


def render_system_prompt() -> str:
    """Return the PM Agent's version-11 system prompt text."""
    return _render_v10() + _ATTACHMENT_RULES
