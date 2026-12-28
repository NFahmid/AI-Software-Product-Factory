"""Versioned walk prompts (acceptance criteria to browser steps)."""

from gtaf_factory.prompts.walk.v1 import PROMPT_VERSION as _V1
from gtaf_factory.prompts.walk.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.walk.v2 import PROMPT_VERSION as _V2
from gtaf_factory.prompts.walk.v2 import render_system_prompt as _render_v2
from gtaf_factory.prompts.walk.v2 import render_user_prompt

CURRENT_PROMPT_VERSION = _V2


def render_system_prompt(
    version: str = CURRENT_PROMPT_VERSION, *, app_description: str = "a web app"
) -> str:
    if version == _V2:
        return _render_v2(app_description)
    if version == _V1:
        return _render_v1()
    raise ValueError(f"Unknown walk prompt version: {version!r}")


__all__ = ["CURRENT_PROMPT_VERSION", "render_system_prompt", "render_user_prompt"]
