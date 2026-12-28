"""Product Manager Agent prompt templates, versioned.

``CURRENT_PROMPT_VERSION`` / ``render_current_system_prompt`` are what
``gtaf_factory.agents.pm`` uses by default. A future prompt revision adds a new
``v2.py`` module and updates ``CURRENT_PROMPT_VERSION`` here, without
agent code changing — each historical version stays importable so an
``Artefact.prompt_version`` value recorded in the past can always be
traced back to the exact prompt text that produced it.
"""

from gtaf_factory.prompts.pm.v1 import PROMPT_VERSION as _V1_VERSION
from gtaf_factory.prompts.pm.v1 import render_system_prompt as _render_v1
from gtaf_factory.prompts.pm.v2 import PROMPT_VERSION as _V2_VERSION
from gtaf_factory.prompts.pm.v2 import render_system_prompt as _render_v2
from gtaf_factory.prompts.pm.v3 import PROMPT_VERSION as _V3_VERSION
from gtaf_factory.prompts.pm.v3 import render_system_prompt as _render_v3
from gtaf_factory.prompts.pm.v4 import PROMPT_VERSION as _V4_VERSION
from gtaf_factory.prompts.pm.v4 import render_system_prompt as _render_v4
from gtaf_factory.prompts.pm.v5 import PROMPT_VERSION as _V5_VERSION
from gtaf_factory.prompts.pm.v5 import render_system_prompt as _render_v5
from gtaf_factory.prompts.pm.v6 import PROMPT_VERSION as _V6_VERSION
from gtaf_factory.prompts.pm.v6 import render_system_prompt as _render_v6
from gtaf_factory.prompts.pm.v7 import PROMPT_VERSION as _V7_VERSION
from gtaf_factory.prompts.pm.v7 import render_system_prompt as _render_v7
from gtaf_factory.prompts.pm.v8 import PROMPT_VERSION as _V8_VERSION
from gtaf_factory.prompts.pm.v8 import render_system_prompt as _render_v8
from gtaf_factory.prompts.pm.v9 import PROMPT_VERSION as _V9_VERSION
from gtaf_factory.prompts.pm.v9 import render_system_prompt as _render_v9
from gtaf_factory.prompts.pm.v10 import PROMPT_VERSION as _V10_VERSION
from gtaf_factory.prompts.pm.v10 import render_system_prompt as _render_v10
from gtaf_factory.prompts.pm.v11 import PROMPT_VERSION as _V11_VERSION
from gtaf_factory.prompts.pm.v11 import render_system_prompt as _render_v11

CURRENT_PROMPT_VERSION = _V10_VERSION
#: The current prompt plus the rules for a request that came with files.
ATTACHMENTS_PROMPT_VERSION = _V11_VERSION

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
}


def render_system_prompt(version: str = CURRENT_PROMPT_VERSION) -> str:
    """Render the PM system prompt for a specific (or the current) version."""
    try:
        renderer = _VERSIONS[version]
    except KeyError as exc:
        raise ValueError(f"Unknown PM prompt version: {version!r}") from exc
    return renderer()


__all__ = ["ATTACHMENTS_PROMPT_VERSION", "CURRENT_PROMPT_VERSION", "render_system_prompt"]
