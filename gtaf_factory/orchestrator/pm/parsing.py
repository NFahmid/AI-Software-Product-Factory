"""Parses the PM Agent's raw completion text into opportunity/story dicts.

Kept separate from ``gtaf_factory.orchestrator.pm.service`` so the "is this even
JSON, does it have the two expected top-level keys" concern is isolated
from orchestration/retry/persistence logic. This module does not perform
schema validation itself — ``gtaf_factory.orchestrator.validation.ArtefactValidator``
is the sole authority for that: model output is never treated as valid
simply because the model returned JSON.
"""

import json
import re
from dataclasses import dataclass
from typing import Any

from gtaf_factory.factory_common.json_repair import parse_model_json, repair_keys
from gtaf_factory.schemas.product_opportunity import ProductOpportunityArtefact
from gtaf_factory.schemas.user_story import UserStoryArtefact

_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class ParsedPMOutput:
    opportunity: dict[str, Any]
    user_story: dict[str, Any]


class PMOutputParseError(Exception):
    """Raised when the raw PM completion is not the expected top-level JSON shape.

    Distinct from a schema ``ValidationResult`` failure: this is "the
    response wasn't even the {opportunity, user_story} envelope we asked
    for," which the retry loop treats the same way as a structural
    validation failure (feed the error back, retry).
    """


def parse_pm_output(raw_content: str) -> ParsedPMOutput:
    """Parse ``raw_content`` into its opportunity/user_story dicts.

    Tolerates a model wrapping the JSON in a Markdown code fence despite
    being instructed not to (models do this often enough in practice
    that rejecting it outright would waste a retry attempt on a
    trivially-recoverable formatting slip) but performs no other
    correction — anything else wrong with the content is left for schema
    validation to report precisely.
    """
    try:
        parsed, _repaired = parse_model_json(raw_content)
    except json.JSONDecodeError as exc:
        raise PMOutputParseError(f"PM Agent response was not valid JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise PMOutputParseError("PM Agent response must be a JSON object.")

    missing = [key for key in ("opportunity", "user_story") if key not in parsed]
    if missing:
        raise PMOutputParseError(
            f"PM Agent response is missing required top-level key(s): {missing}"
        )

    opportunity, user_story = parsed["opportunity"], parsed["user_story"]
    if not isinstance(opportunity, dict) or not isinstance(user_story, dict):
        raise PMOutputParseError('"opportunity" and "user_story" must both be JSON objects.')

    repair_keys(opportunity, ProductOpportunityArtefact)
    repair_keys(user_story, UserStoryArtefact)
    return ParsedPMOutput(opportunity=opportunity, user_story=user_story)
