"""Parse the Design Agent envelope without performing schema validation."""

import json
import re
from typing import Any, get_args

from gtaf_factory.factory_common.json_repair import parse_model_json, repair_keys
from gtaf_factory.schemas.design import DesignArtefact, RuntimeStep

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class DesignOutputParseError(Exception):
    """Raised when a model response is not a Design JSON object."""


def parse_design_output(raw_content: str) -> dict[str, Any]:
    """Parse one JSON object, tolerating an accidental Markdown fence."""
    try:
        parsed, _repaired = parse_model_json(raw_content)
    except json.JSONDecodeError as exc:
        raise DesignOutputParseError(f"Design Agent response was not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise DesignOutputParseError("Design Agent response must be a JSON object.")
    repair_keys(parsed, DesignArtefact)
    _drop_unrunnable_steps(parsed)
    return parsed


def _drop_unrunnable_steps(design: dict[str, Any]) -> None:
    """``runtime_steps`` is optional; one an automated driver cannot run is left out.

    A model writes a web story's steps with actions it invented ("scroll", "click") that the
    driver's list does not have, and one such step used to fail the whole design. A scenario with
    any step the driver cannot run loses all its runtime steps (a partial list could mislead the
    driver); its plain-text ``steps`` stay as they are.
    """
    allowed = set(get_args(RuntimeStep.model_fields["action"].annotation))
    scenarios = design.get("test_scenarios")
    if not isinstance(scenarios, list):
        return
    for scenario in scenarios:
        steps = scenario.get("runtime_steps") if isinstance(scenario, dict) else None
        if not isinstance(steps, list):
            continue
        if any(not isinstance(step, dict) or step.get("action") not in allowed for step in steps):
            scenario["runtime_steps"] = []
