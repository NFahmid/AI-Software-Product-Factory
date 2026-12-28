"""Repo Profile Agent prompt templates, versioned (same registry shape as ``gtaf_factory.prompts.pm``)."""

from gtaf_factory.prompts.repo_profile.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.repo_profile.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.repo_profile.v2 import PROMPT_VERSION as _V2_VERSION
from gtaf_factory.prompts.repo_profile.v2 import render_system_prompt as _render_v2
from gtaf_factory.prompts.repo_profile.v3 import PROMPT_VERSION as _V3_VERSION
from gtaf_factory.prompts.repo_profile.v3 import render_system_prompt as _render_v3
from gtaf_factory.prompts.repo_profile.v4 import PROMPT_VERSION as _V4_VERSION
from gtaf_factory.prompts.repo_profile.v4 import render_system_prompt as _render_v4
from gtaf_factory.prompts.repo_profile.v5 import PROMPT_VERSION as _V5_VERSION
from gtaf_factory.prompts.repo_profile.v5 import render_system_prompt as _render_v5

CURRENT_PROMPT_VERSION = _V5_VERSION

_VERSIONS = {
    _V1_VERSION: _render_v1,
    _V2_VERSION: _render_v2,
    _V3_VERSION: _render_v3,
    _V4_VERSION: _render_v4,
    _V5_VERSION: _render_v5,
}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    """Render the Repo Profile system prompt for a specific (or the current) version."""
    try:
        renderer = _VERSIONS[version]
    except KeyError as exc:
        raise ValueError(f"Unknown repo profile prompt version: {version!r}") from exc
    return renderer()


__all__ = ["CURRENT_PROMPT_VERSION", "render_system_prompt"]
