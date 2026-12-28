"""Product Manager Agent prompt, version 4.

Version 3 plus two rules learnt from workflow f36cadcc, where the request asked for a CLI command
*and* a web button and the story silently kept only the CLI half:

* rule 8: what the story leaves out of the request is never dropped silently; each left-out part is
  listed in "assumptions" as ``DEFERRED: <what>``, which the approval screen shows to the person
  deciding;
* rule 9: the repository profile's non-goals are respected (a story does not ask for what the
  repository says it does not do, unless the request explicitly does, and then says so).

The output schema is unchanged. Version 3 stays importable so stored ``pm-v3`` artefacts keep
tracing to their exact text.
"""

from typing import Final

from gtaf_factory.prompts.pm.v3 import render_system_prompt as _render_v3

PROMPT_VERSION: Final = "pm-v4"

#: The prefix rule 8 puts on a left-out part of the request (``gtaf_factory.cli.product`` highlights it).
DEFERRED_PREFIX: Final = "DEFERRED:"

_V3_RULE_7_END: Final = 'profile in any "source_*_ids" field.\n'
_RULES_8_9: Final = (
    "8. Scope: if the problem statement asks for more than this one story delivers, keep the story "
    "to one coherent, independently useful part, and list EVERY part you leave out in "
    f'"assumptions", each as its own entry starting with "{DEFERRED_PREFIX} " followed by what '
    "was asked and is not in this story. Never drop part of the request silently.\n"
    "9. If the repository profile lists non-goals, do not write acceptance criteria that require "
    "one (for example concurrency handling in a single-user tool) unless the problem statement "
    'explicitly asks for it; in that case say in "assumptions" that it changes a stated '
    "non-goal.\n"
)


def render_system_prompt() -> str:
    """Return the PM Agent's version-4 system prompt text."""
    base = _render_v3()
    if base.count(_V3_RULE_7_END) != 1:
        raise RuntimeError("pm-v3 changed: the anchor for the pm-v4 rules is no longer unique")
    return base.replace(_V3_RULE_7_END, _V3_RULE_7_END + _RULES_8_9)
