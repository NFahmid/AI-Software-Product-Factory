"""Versioned Reviewer Agent prompts."""

from gtaf_factory.prompts.reviewer.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.reviewer.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.reviewer.v2 import PROMPT_VERSION as _V2_VERSION
from gtaf_factory.prompts.reviewer.v2 import render_system_prompt as _render_v2
from gtaf_factory.prompts.reviewer.v3 import PROMPT_VERSION as _V3_VERSION
from gtaf_factory.prompts.reviewer.v3 import render_system_prompt as _render_v3
from gtaf_factory.prompts.reviewer.v4 import PROMPT_VERSION as _V4_VERSION
from gtaf_factory.prompts.reviewer.v4 import render_system_prompt as _render_v4
from gtaf_factory.prompts.reviewer.v5 import PROMPT_VERSION as _V5_VERSION
from gtaf_factory.prompts.reviewer.v5 import render_system_prompt as _render_v5
from gtaf_factory.prompts.reviewer.v6 import PROMPT_VERSION as _V6_VERSION
from gtaf_factory.prompts.reviewer.v6 import render_system_prompt as _render_v6
from gtaf_factory.prompts.reviewer.v7 import PROMPT_VERSION as _V7_VERSION
from gtaf_factory.prompts.reviewer.v7 import render_system_prompt as _render_v7
from gtaf_factory.prompts.reviewer.v8 import PROMPT_VERSION as _V8_VERSION
from gtaf_factory.prompts.reviewer.v8 import render_system_prompt as _render_v8
from gtaf_factory.prompts.reviewer.v9 import PROMPT_VERSION as _V9_VERSION
from gtaf_factory.prompts.reviewer.v9 import render_system_prompt as _render_v9
from gtaf_factory.prompts.reviewer.v10 import PROMPT_VERSION as _V10_VERSION
from gtaf_factory.prompts.reviewer.v10 import render_system_prompt as _render_v10
from gtaf_factory.prompts.reviewer.v11 import PROMPT_VERSION as _V11_VERSION
from gtaf_factory.prompts.reviewer.v11 import render_system_prompt as _render_v11
from gtaf_factory.prompts.reviewer.v12 import PROMPT_VERSION as _V12_VERSION
from gtaf_factory.prompts.reviewer.v12 import render_system_prompt as _render_v12

CURRENT_PROMPT_VERSION = _V11_VERSION
#: Used instead of the current prompt when the request has attached files.
ATTACHMENTS_PROMPT_VERSION = _V12_VERSION

_VERSIONS = {
    _V1_VERSION: _render_v1,
    _V2_VERSION: _render_v2,
    _V3_VERSION: _render_v3,
    _V4_VERSION: _render_v4,
    _V5_VERSION: _render_v5,
    _V6_VERSION: _render_v6,
    _V7_VERSION: _render_v7,
    _V8_VERSION: _render_v8,
    _V9_VERSION: _render_v9,
    _V10_VERSION: _render_v10,
    _V11_VERSION: _render_v11,
    _V12_VERSION: _render_v12,
}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    """Render a specific version of the Reviewer Agent system prompt."""
    try:
        return _VERSIONS[version]()
    except KeyError as exc:
        raise ValueError(f"Unknown Reviewer prompt version: {version!r}") from exc


__all__ = ["ATTACHMENTS_PROMPT_VERSION", "CURRENT_PROMPT_VERSION", "render_system_prompt"]
