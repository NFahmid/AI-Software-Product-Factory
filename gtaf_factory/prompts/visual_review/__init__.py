"""Versioned visual review prompts.

``v1`` compares a changed web page with a reference page of the product (the default). ``v2`` judges
the screens of a mobile app on their own, against the story (``APP_PROMPT_VERSION``). ``v3`` is a call of its
own that compares the changed screens with the mockups attached to the request, advisory only
(``MOCKUP_PROMPT_VERSION``).
"""

from gtaf_factory.prompts.visual_review.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.visual_review.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.visual_review.v2 import PROMPT_VERSION as _V2_VERSION
from gtaf_factory.prompts.visual_review.v2 import render_system_prompt as _render_v2
from gtaf_factory.prompts.visual_review.v3 import PROMPT_VERSION as _V3_VERSION
from gtaf_factory.prompts.visual_review.v3 import render_system_prompt as _render_v3

CURRENT_PROMPT_VERSION = _V1_VERSION
APP_PROMPT_VERSION = _V2_VERSION
MOCKUP_PROMPT_VERSION = _V3_VERSION

_VERSIONS = {_V1_VERSION: _render_v1, _V2_VERSION: _render_v2, _V3_VERSION: _render_v3}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    try:
        return _VERSIONS[version]()
    except KeyError as exc:
        raise ValueError(f"Unknown visual review prompt version: {version!r}") from exc


__all__ = [
    "APP_PROMPT_VERSION",
    "CURRENT_PROMPT_VERSION",
    "MOCKUP_PROMPT_VERSION",
    "render_system_prompt",
]
