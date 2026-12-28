"""Product Manager Agent prompt, version 3.

Version 2 plus one rule about the repository profile. From pm-v3 on the PM Agent may be given a
generated summary of the target repository (what already exists, what limits it) as a separate,
labelled message. Rule 7 says how to use it: to keep the story consistent with the repository, never
as evidence. The output schema is unchanged, so overlaps and conflicts go in the existing free-text
``assumptions`` and ``dependencies`` fields. When no profile is given the rule has nothing to act
on and the PM Agent behaves as under pm-v2. Everything else is version 2's text, which stays
importable unchanged so ``Artefact.prompt_version == "pm-v2"`` keeps tracing to it.
"""

from typing import Final

from gtaf_factory.prompts.pm.v2 import render_system_prompt as _render_v2

PROMPT_VERSION: Final = "pm-v3"

_V2_RULE_6_END: Final = "is an assumption, not a fact.\n"
_RULE_7: Final = (
    "7. You may be given a generated profile of the target repository, as a separate message "
    "labelled as reference data. It is not evidence about users, customers or research, and it "
    "can be wrong or out of date. Use it only to stay consistent with what exists: do not write "
    "a story for a capability the profile lists as existing, and do not contradict its "
    "constraints. If your story overlaps or conflicts with an existing feature, name that feature "
    'in "assumptions" or "dependencies" instead of silently duplicating or replacing it. A '
    "feature marked [unverified] may not exist; treat it as an assumption. Never cite the "
    'profile in any "source_*_ids" field.\n'
)


def render_system_prompt() -> str:
    """Return the PM Agent's version-3 system prompt text."""
    base = _render_v2()
    if base.count(_V2_RULE_6_END) != 1:
        raise RuntimeError("pm-v2 changed: the anchor for the pm-v3 rule is no longer unique")
    return base.replace(_V2_RULE_6_END, _V2_RULE_6_END + _RULE_7)
