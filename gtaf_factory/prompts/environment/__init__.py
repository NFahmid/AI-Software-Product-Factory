"""Environment Agent prompt templates, versioned (same registry shape as ``gtaf_factory.prompts.stack``)."""

from gtaf_factory.prompts.environment.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.environment.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.environment.v2 import PROMPT_VERSION as _V2_VERSION
from gtaf_factory.prompts.environment.v2 import render_system_prompt as _render_v2

CURRENT_PROMPT_VERSION = _V2_VERSION

_VERSIONS = {_V1_VERSION: _render_v1, _V2_VERSION: _render_v2}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    """Render the Environment Agent system prompt for a specific (or the current) version."""
    try:
        renderer = _VERSIONS[version]
    except KeyError as exc:
        raise ValueError(f"Unknown environment prompt version: {version!r}") from exc
    return renderer()


__all__ = ["CURRENT_PROMPT_VERSION", "render_system_prompt"]
