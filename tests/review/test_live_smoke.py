"""Optional live smoke test: one real Reviewer call. Costs money, so it is opt-in twice over.

Skipped unless an OpenRouter API key is configured AND ``REVIEWER_LIVE_TEST=1`` is set (a key in
``.env`` alone, which a developer machine usually has, does not run it). It asserts only that
the real model's answer survives the same parse, schema and guardrail path the service uses; it
does not assert a verdict.
"""

from __future__ import annotations

import os

import pytest

from gtaf_factory.agents.reviewer import ReviewerAgent, check_review_guardrails, parse_review_output
from gtaf_factory.agents.reviewer.context import DiffFileInput, DiffInput
from gtaf_factory.database.config import settings
from gtaf_factory.integrations.llm.factory import build_reviewer_llm_provider
from gtaf_factory.schemas.review import ReviewArtefact
from tests.review.support import BASE_SHA, HEAD_SHA, pure_context

pytestmark = pytest.mark.live_llm


@pytest.mark.skipif(
    not settings.openrouter_api_key or os.environ.get("REVIEWER_LIVE_TEST") != "1",
    reason="live Reviewer test: set REVIEWER_LIVE_TEST=1 and OPENROUTER_API_KEY (costs money)",
)
def test_a_real_model_returns_a_review_that_passes_schema_and_guardrails() -> None:
    patch = (
        "@@ -1,3 +1,12 @@\n"
        "+def reschedule(session, new_date):\n"
        "+    session['date'] = new_date\n"
        "+    return session\n"
    )
    context = pure_context(
        diff=DiffInput(BASE_SHA, HEAD_SHA, [DiffFileInput("app.py", "added", 3, 0, patch=patch)])
    )

    output = ReviewerAgent(build_reviewer_llm_provider(settings)).generate(context)

    candidate = parse_review_output(output.raw_content)
    candidate["review_id"] = context.review_id
    candidate["source_engineering_run_id"] = context.engineering_run_id
    content = ReviewArtefact.model_validate(candidate).model_dump(mode="json")
    assert check_review_guardrails(content, ci_passed=context.ci.passed) == []
