"""Tests for ``gtaf_factory.integrations.llm.openrouter.OpenRouterAdapter``.

Every test injects an ``httpx.Client`` built on ``httpx.MockTransport``
(no `respx` dependency needed, and no real network call ever happens),
because the automated suite must not depend on live LLM calls.
"""

import httpx
import pytest

from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMEmptyResponseError,
    LLMRateLimitError,
    LLMResponseFormatError,
    LLMServerError,
)
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.types import LLMMessage, LLMRole


def _adapter(handler, fallback_models=()) -> OpenRouterAdapter:
    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport)
    return OpenRouterAdapter(
        api_key="test-key",
        default_model="qwen/qwen3.8-27b:free",
        fallback_models=fallback_models,
        client=client,
    )


def _messages() -> list[LLMMessage]:
    return [LLMMessage(role=LLMRole.USER, content="hello")]


def test_complete_returns_normalized_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-key"
        return httpx.Response(
            200,
            json={
                "model": "qwen/qwen3.8-27b:free",
                "choices": [{"message": {"content": "hi there"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            },
        )

    response = _adapter(handler).complete(_messages())
    assert response.content == "hi there"
    assert response.provider == "openrouter"
    assert response.usage.input_tokens == 10
    assert response.usage.output_tokens == 3
    assert response.estimated_cost_usd is None


def test_complete_without_usage_leaves_token_fields_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "hi"}}]})

    response = _adapter(handler).complete(_messages())
    assert response.usage.input_tokens is None
    assert response.usage.output_tokens is None


def test_model_override_is_sent_in_payload() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"model": "x", "choices": [{"message": {"content": "ok"}}]})

    _adapter(handler).complete(_messages(), model="qwen/qwen3-coder:free")
    assert captured["body"]["model"] == "qwen/qwen3-coder:free"


def test_401_raises_authentication_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid key"})

    with pytest.raises(LLMAuthenticationError):
        _adapter(handler).complete(_messages())


def test_429_raises_rate_limit_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    with pytest.raises(LLMRateLimitError):
        _adapter(handler).complete(_messages())


def test_rate_limit_tries_fallback_models_in_order() -> None:
    requested_models = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        requested_models.append(json.loads(request.content)["model"])
        if len(requested_models) < 3:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(
            200,
            json={
                "model": requested_models[-1],
                "choices": [{"message": {"content": "fallback response"}}],
            },
        )

    response = _adapter(
        handler,
        fallback_models=("qwen/qwen3-coder:free", "deepseek/deepseek-r1:free"),
    ).complete(_messages())

    assert requested_models == [
        "qwen/qwen3.8-27b:free",
        "qwen/qwen3-coder:free",
        "deepseek/deepseek-r1:free",
    ]
    assert response.content == "fallback response"
    assert response.model == "deepseek/deepseek-r1:free"


def test_rate_limit_raises_after_all_fallback_models_fail() -> None:
    requested_models = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        requested_models.append(json.loads(request.content)["model"])
        return httpx.Response(429, json={"error": "rate limited"})

    with pytest.raises(LLMRateLimitError):
        _adapter(handler, fallback_models=("qwen/qwen3-coder:free",)).complete(_messages())

    assert requested_models == [
        "qwen/qwen3.8-27b:free",
        "qwen/qwen3-coder:free",
    ]


def test_500_raises_server_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="internal error")

    with pytest.raises(LLMServerError):
        _adapter(handler).complete(_messages())


def test_malformed_response_raises_response_format_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": "shape"})

    with pytest.raises(LLMResponseFormatError):
        _adapter(handler).complete(_messages())


@pytest.mark.parametrize("content", [None, "", "   \n"])
def test_empty_completion_raises_empty_response_error(content) -> None:
    """Regression: ``content: null`` used to reach the PM parser as ``None``
    and crash with an AttributeError (HTTP 500) instead of a typed error."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"model": "m", "choices": [{"message": {"content": content}}]}
        )

    with pytest.raises(LLMEmptyResponseError):
        _adapter(handler).complete(_messages())


def test_empty_completion_tries_next_fallback_model() -> None:
    requested_models = []

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        model = json.loads(request.content)["model"]
        requested_models.append(model)
        content = None if len(requested_models) == 1 else "fallback response"
        return httpx.Response(
            200, json={"model": model, "choices": [{"message": {"content": content}}]}
        )

    response = _adapter(handler, fallback_models=("deepseek/deepseek-r1:free",)).complete(
        _messages()
    )

    assert requested_models == ["qwen/qwen3.8-27b:free", "deepseek/deepseek-r1:free"]
    assert response.content == "fallback response"


def test_supports_structured_output_is_false() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        return httpx.Response(200, json={})

    assert _adapter(handler).supports_structured_output() is False


def test_the_provider_name_labels_the_response() -> None:
    """An OpenAI-compatible endpoint served by this client must not be reported as OpenRouter:
    the Reviewer's independence record names the provider that really answered."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://llm.example.test/v1/chat/completions"
        return httpx.Response(
            200, json={"model": "vendor/m", "choices": [{"message": {"content": "hi"}}]}
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    adapter = OpenRouterAdapter(
        api_key="k",
        default_model="vendor/m",
        base_url="https://llm.example.test/v1",
        client=client,
        provider_name="openai_compatible",
    )

    response = adapter.complete(_messages())

    assert response.provider == "openai_compatible" and response.model == "vendor/m"


def _response_with_usage(usage: object):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"model": "m", "choices": [{"message": {"content": "hi"}}], "usage": usage},
        )

    return _adapter(handler).complete(_messages())


def test_the_cost_openrouter_reports_is_passed_on() -> None:
    # Found in a real run: OpenRouter returns usage.cost; it used to be dropped.
    response = _response_with_usage({"prompt_tokens": 10, "completion_tokens": 3, "cost": 9.35e-06})
    assert response.estimated_cost_usd == pytest.approx(9.35e-06)


@pytest.mark.parametrize("bad", [None, "0.01", -1, True])
def test_a_missing_or_malformed_cost_is_none_never_a_guess(bad) -> None:
    response = _response_with_usage({"prompt_tokens": 10, "completion_tokens": 3, "cost": bad})
    assert response.estimated_cost_usd is None


def test_a_refused_request_is_its_own_error_that_a_retry_cannot_cure() -> None:
    from gtaf_factory.integrations.llm.exceptions import LLMRequestRejectedError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="invalid request")

    with pytest.raises(LLMRequestRejectedError):
        _adapter(handler).complete(_messages())


def test_a_429_carries_the_retry_after_the_provider_sent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "12"})

    with pytest.raises(LLMRateLimitError) as raised:
        _adapter(handler).complete(_messages())
    assert raised.value.retry_after == 12.0


@pytest.mark.parametrize("header", [None, "soon", "-3", "999999"])
def test_a_missing_or_unusable_retry_after_is_none(header: str | None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": header} if header else {})

    with pytest.raises(LLMRateLimitError) as raised:
        _adapter(handler).complete(_messages())
    assert raised.value.retry_after is None


def test_a_connection_failure_is_a_connection_error() -> None:
    from gtaf_factory.integrations.llm.exceptions import LLMConnectionError

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("name resolution failed")

    with pytest.raises(LLMConnectionError):
        _adapter(handler).complete(_messages())
