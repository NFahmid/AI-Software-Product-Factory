"""Design Agent prompt, version 7.

v6 plus data contracts and testable scenarios. The audit
of six Flutter merge requests found designs that assumed fields that do not exist ("Event.ceYear"),
a type the code does not have ("year" as a String "5 AH" for an ``int?`` CE year), and test
scenarios on invented values that encoded the bug. v7 adds:

* ``data_contracts``: every stored field the design reads or shows, with the type the repository
  profile gives it and the formatter the code already shows it through;
* per scenario: ``level``, ``intent`` (``new_behaviour`` must fail on the code before the change,
  ``preserved_behaviour`` must pass on it), ``fixture_values`` from the profile's real data, and
  structured ``runtime_steps`` a runtime driver can execute.

Checked by ``gtaf_factory.orchestrator.validation.grounding_validator``. Built from v6 by exact replacement.
"""

from typing import Final

from gtaf_factory.prompts.design.v6 import render_system_prompt as _render_v6

PROMPT_VERSION: Final = "design-v7"

_SECTION_ANCHOR: Final = "# The ui_consistency section"
_DATA_RULES: Final = """\
# Data contracts and testable scenarios

When the project context lists grounding facts (fields fld:..., stored data, formatters fmt:...,
invariants inv:...), the design MUST be built on them:

- "data_contracts": one entry per stored field the design reads or shows: "field_id" copied from
  the facts, "type" exactly as the facts give it (never a type you assume), "format_via" the
  formatter the facts list for that field (the code already shows it through it; keep using it),
  "sample_values" and "boundaries" taken from the stored data (minimum, maximum, null).
- Every test scenario has "level" (unit, component, integration, e2e) and "intent":
  "new_behaviour" for what the story adds or changes (such a test must fail on today's code) and
  "preserved_behaviour" for what must keep working (it must pass on today's code). Give at least one
  "preserved_behaviour" scenario for each behaviour the story says must not change, and one
  "new_behaviour" scenario for each behaviour change.
- "fixture_values": the values the test uses, at least one taken from the stored data for each data
  contract it involves, plus the boundaries. Never invent values the data cannot hold.
- When the story touches an invariant (for a scope such as inv:scope:book: every query is limited
  to the current book), add a scenario that checks it holds, e.g. by switching the scope value.
- "runtime_steps" (optional): the scenario as steps an automated driver can run, each
  {"action": launch | goto | request | run | tap | input | back | kill_restart | switch_scope |
  wait_idle | expect_text | expect_absent | expect_status, "target": "...", "value": "..."}.

"""
_SCENARIO_ANCHOR: Final = '      "expected_result": "<observable result>"\n    }\n  ],'
_SCENARIO_V7: Final = (
    '      "expected_result": "<observable result>",\n'
    '      "level": "unit" | "component" | "integration" | "e2e",\n'
    '      "intent": "new_behaviour" | "preserved_behaviour",\n'
    '      "fixture_values": ["<real value>", ...],\n'
    '      "runtime_steps": [{"action": "<action>", "target": "<what>", "value": "<value>"}]\n'
    "    }\n"
    "  ],"
)
_CONTRACT_ANCHOR: Final = (
    '  "limitations": ["<limitation or open question>", ...],\n  "ui_consistency": null | {'
)
_CONTRACT_V7: Final = (
    '  "limitations": ["<limitation or open question>", ...],\n'
    '  "data_contracts": [{"field_id": "fld:<Entity>.<field>", "type": "<as the facts give it>", '
    '"format_via": "fmt:<name>" | null, "sample_values": ["<real value>"], '
    '"boundaries": ["<min>", "<max>", "null"]}],\n'
    '  "ui_consistency": null | {'
)


def _replace_once(text: str, anchor: str, replacement: str) -> str:
    if text.count(anchor) != 1:
        raise RuntimeError(f"design-v6 changed: anchor not found exactly once: {anchor[:50]!r}")
    return text.replace(anchor, replacement)


def render_system_prompt() -> str:
    """Return the Design Agent's version-7 system prompt text."""
    text = _render_v6()
    text = _replace_once(text, _SECTION_ANCHOR, _DATA_RULES + _SECTION_ANCHOR)
    text = _replace_once(text, _SCENARIO_ANCHOR, _SCENARIO_V7)
    return _replace_once(text, _CONTRACT_ANCHOR, _CONTRACT_V7)
