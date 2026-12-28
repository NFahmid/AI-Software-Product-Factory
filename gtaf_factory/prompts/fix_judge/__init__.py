"""Versioned fix-judge prompts (is a changed agent prompt's answer better?)."""

from gtaf_factory.prompts.fix_judge.v1 import PROMPT_VERSION as _V1
from gtaf_factory.prompts.fix_judge.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.fix_judge.v1 import render_user_prompt

CURRENT_PROMPT_VERSION = _V1
_VERSIONS = {_V1: _render_v1}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    try:
        return _VERSIONS[version]()
    except KeyError as exc:
        raise ValueError(f"Unknown fix-judge prompt version: {version!r}") from exc


__all__ = ["CURRENT_PROMPT_VERSION", "render_system_prompt", "render_user_prompt"]
