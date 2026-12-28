"""The vision agent judges a web page against a reference (prompt v1) or an app's own screens (v2).

The Flutter check calls ``review(..., app=True)``. Its own tests replace the model call, so a
missing ``app`` option on the agent went unnoticed until a real run crashed the visual check.
"""

from gtaf_factory.agents.visual_review.agent import Shot, VisualReviewAgent
from gtaf_factory.prompts.visual_review import (
    APP_PROMPT_VERSION,
    CURRENT_PROMPT_VERSION,
    render_system_prompt,
)
from tests.fakes.llm_provider import FakeLLMProvider

ANSWER = (
    '{"verdict": "consistent", "issues": [], "summary": "The screen shows what the story asks."}'
)
SHOTS = [Shot("CHANGED shows 3 min read mobile", b"\x89PNG\r\n")]


def test_a_web_review_uses_the_reference_comparison_prompt() -> None:
    llm = FakeLLMProvider(responses=[ANSWER])

    out = VisualReviewAgent(llm).review(SHOTS, "{}")

    assert out.error is None and out.review is not None
    assert out.prompt_version == CURRENT_PROMPT_VERSION
    assert llm.calls[0][0].content == render_system_prompt(CURRENT_PROMPT_VERSION)


def test_an_app_review_judges_the_screens_on_their_own_with_the_app_prompt() -> None:
    llm = FakeLLMProvider(responses=[ANSWER])

    out = VisualReviewAgent(llm).review(SHOTS, "{}", app=True)

    assert out.error is None and out.review is not None
    assert out.prompt_version == APP_PROMPT_VERSION != CURRENT_PROMPT_VERSION
    assert llm.calls[0][0].content == render_system_prompt(APP_PROMPT_VERSION)


def test_the_prompt_version_of_a_failed_app_review_is_still_the_app_one() -> None:
    llm = FakeLLMProvider(responses=["not json", "still not json"])

    out = VisualReviewAgent(llm).review(SHOTS, "{}", app=True)

    assert out.review is None and out.error
    assert out.prompt_version == APP_PROMPT_VERSION
