"""Versioned Meta-Diagnostician Agent prompts."""

from gtaf_factory.prompts.meta_diagnostician.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.meta_diagnostician.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.meta_diagnostician.v2 import PROMPT_VERSION as _V2_VERSION
from gtaf_factory.prompts.meta_diagnostician.v2 import render_system_prompt as _render_v2

CURRENT_PROMPT_VERSION = _V2_VERSION

_VERSIONS = {_V1_VERSION: _render_v1, _V2_VERSION: _render_v2}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    try:
        return _VERSIONS[version]()
    except KeyError as exc:
        raise ValueError(f"Unknown Meta-Diagnostician prompt version: {version!r}") from exc


__all__ = ["CURRENT_PROMPT_VERSION", "render_system_prompt"]
