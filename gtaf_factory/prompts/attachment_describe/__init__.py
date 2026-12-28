"""Versioned attachment description prompts."""

from gtaf_factory.prompts.attachment_describe.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.attachment_describe.v1 import render_system_prompt as _render_v1

CURRENT_PROMPT_VERSION = _V1_VERSION

_VERSIONS = {_V1_VERSION: _render_v1}


def render_system_prompt(max_chars: int, version: str = CURRENT_PROMPT_VERSION) -> str:
    try:
        return _VERSIONS[version](max_chars)
    except KeyError as exc:
        raise ValueError(f"Unknown attachment description prompt version: {version!r}") from exc


__all__ = ["CURRENT_PROMPT_VERSION", "render_system_prompt"]
