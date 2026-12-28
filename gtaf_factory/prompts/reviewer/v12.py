"""Reviewer Agent prompt, version 12: version 11 plus the rules for files attached to the request.

Used only for a workflow that has attached files (``ATTACHMENTS_PROMPT_VERSION``); the others are
reviewed with the current prompt unchanged.
"""

import json
from typing import Final

from gtaf_factory.prompts.reviewer import v10, v11

PROMPT_VERSION: Final = "reviewer-v12"
EXAMPLE_OUTPUT = v11.EXAMPLE_OUTPUT

_SYSTEM_PROMPT: Final = v11._SYSTEM_PROMPT + v10._ATTACHMENT_RULES


def render_system_prompt() -> str:
    """Return the versioned Reviewer Agent system prompt."""
    return _SYSTEM_PROMPT.replace("{example}", json.dumps(EXAMPLE_OUTPUT, indent=2))
