"""Streaming from ``OpenRouterAdapter`` and the stream parser, offline.

The adapter gets an ``httpx.Client`` on ``httpx.MockTransport`` that answers with the text of a
Server-Sent-Events stream, in the shape OpenRouter documents (comment lines, delta chunks, a final
chunk with ``usage`` and ``usage.cost``, ``data: [DONE]``, an ``error`` chunk after HTTP 200).
"""

from __future__ import annotations

import json
from collections.abc import Callable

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
from gtaf_factory.integrations.llm.provider import consume_stream
from gtaf_factory.integrations.llm.streaming import iter_sse_data
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole
from tests.fakes.llm_provider import FakeLLMProvider


def chunk(text: str | None = None, *, finish: str | None = None, **extra: object) -> str:
    choice: dict[str, object] = {"index": 0, "delta": {} if text is None else {"content": text}}
    choice["finish_reason"] = finish
    body = {"id": "gen-1", "model": "deepseek/served", "choices": [choice], **extra}
    return f"data: {json.dumps(body)}\n\n"


def final_chunk(usage: dict[str, object]) -> str:
    # OpenRouter's last chunk before [DONE]: an empty delta, the finish reason again, the usage.
    return chunk("", finish="stop", usage=usage)


DONE = "data: [DONE]\n\n"
COMMENT = ": OPENROUTER PROCESSING\n\n"


def sse(*events: str) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content="".join(events).encode()
    )


def adapter(
    handler: Callable[[httpx.Request], httpx.Response], fallbacks: tuple[str, ...] = ()
) -> OpenRouterAdapter:
    return OpenRouterAdapter(
        api_key="test-key",
        default_model="primary/model",
        fallback_models=fallbacks,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def messages() -> list[LLMMessage]:
    return [LLMMessage(role=LLMRole.USER, content="hello")]


def run(a: OpenRouterAdapter) -> tuple[list[str], LLMResponse]:
    deltas: list[str] = []
    response = consume_stream(a.stream(messages()), deltas.append)
    return deltas, response


# ----- the happy path ---------------------------------------------------------------------


def test_deltas_arrive_in_order_and_the_last_item_is_the_full_response() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        assert request.headers["Authorization"] == "Bearer test-key"
        return sse(
            COMMENT,
            chunk("Hel"),
            COMMENT,
            chunk("lo "),
            chunk("world", finish="stop"),
            final_chunk({"prompt_tokens": 11, "completion_tokens": 4, "cost": 0.000123}),
            DONE,
        )

    deltas, response = run(adapter(handler))

    assert seen[0]["stream"] is True
    assert deltas == ["Hel", "lo ", "world"]
    assert response.content == "Hello world"
    assert response.model == "deepseek/served"
    assert response.provider == "openrouter"
    assert (response.usage.input_tokens, response.usage.output_tokens) == (11, 4)
    assert response.estimated_cost_usd == pytest.approx(0.000123)


def test_a_stream_without_cost_leaves_the_cost_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return sse(
            chunk("ok", finish="stop"),
            final_chunk({"prompt_tokens": 5, "completion_tokens": 1}),
            DONE,
        )

    _, response = run(adapter(handler))
    assert response.estimated_cost_usd is None
    assert response.usage.input_tokens == 5


def test_a_stream_without_any_usage_leaves_tokens_and_cost_none() -> None:
    _, response = run(adapter(lambda r: sse(chunk("ok", finish="stop"), DONE)))
    assert response.usage.input_tokens is None and response.usage.output_tokens is None
    assert response.estimated_cost_usd is None


@pytest.mark.parametrize("bad", [None, "0.01", -1, True])
def test_a_malformed_stream_cost_is_none_never_a_guess(bad: object) -> None:
    usage = {"prompt_tokens": 1, "completion_tokens": 1, "cost": bad}
    _, response = run(adapter(lambda r: sse(chunk("ok", finish="stop"), final_chunk(usage), DONE)))
    assert response.estimated_cost_usd is None


def test_a_usage_chunk_with_no_choices_is_accepted() -> None:
    # The OpenAI shape of the last chunk: an empty ``choices`` array.
    usage = {"id": "g", "choices": [], "usage": {"prompt_tokens": 2, "completion_tokens": 3}}
    events = [chunk("hi", finish="stop"), f"data: {json.dumps(usage)}\n\n", DONE]
    _, response = run(adapter(lambda r: sse(*events)))
    assert response.usage.output_tokens == 3


def test_the_complete_and_stream_results_agree() -> None:
    complete_json = {
        "model": "deepseek/served",
        "choices": [{"message": {"content": "Hello world"}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 4, "cost": 0.000123},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return sse(
                chunk("Hello ", finish=None),
                chunk("world", finish="stop"),
                final_chunk({"prompt_tokens": 11, "completion_tokens": 4, "cost": 0.000123}),
                DONE,
            )
        return httpx.Response(200, json=complete_json)

    a = adapter(handler)
    assert run(a)[1] == a.complete(messages())


# ----- failures ---------------------------------------------------------------------------


def test_an_error_chunk_after_some_text_fails_the_stream_and_the_text_is_void() -> None:
    error = {"id": "g", "error": {"code": "server_error", "message": "Provider disconnected"}}
    events = [chunk("partial "), f"data: {json.dumps(error)}\n\n", DONE]
    got: list[str] = []
    with pytest.raises(LLMServerError, match="Provider disconnected"):
        consume_stream(adapter(lambda r: sse(*events)).stream(messages()), got.append)
    assert got == ["partial "]  # delivered before the failure; the caller discards them


def test_an_error_only_stream_is_a_failure_not_an_empty_answer() -> None:
    error = {"error": {"code": 502, "message": "upstream"}}
    with pytest.raises(LLMServerError):
        run(adapter(lambda r: sse(f"data: {json.dumps(error)}\n\n")))


def test_a_stream_that_just_stops_is_a_failure_not_a_short_answer() -> None:
    with pytest.raises(LLMServerError, match="before the answer was complete"):
        run(adapter(lambda r: sse(chunk("half an ans"))))


def test_finish_reason_error_without_an_error_object_fails() -> None:
    with pytest.raises(LLMServerError):
        run(adapter(lambda r: sse(chunk("x"), chunk("", finish="error"), DONE)))


def test_an_empty_answer_is_an_empty_response_error() -> None:
    with pytest.raises(LLMEmptyResponseError):
        run(adapter(lambda r: sse(chunk("", finish="stop"), DONE)))


def test_garbage_in_the_stream_is_a_format_error() -> None:
    with pytest.raises(LLMResponseFormatError):
        run(adapter(lambda r: sse("data: {not json\n\n")))


def test_a_refused_key_is_raised_before_any_stream() -> None:
    with pytest.raises(LLMAuthenticationError):
        run(adapter(lambda r: httpx.Response(401, text="no")))


def test_a_connection_dropped_mid_stream_is_a_connection_error() -> None:
    from gtaf_factory.integrations.llm.exceptions import LLMConnectionError

    class Dropping(httpx.SyncByteStream):
        def __iter__(self):  # type: ignore[no-untyped-def]
            yield chunk("partial").encode()
            raise httpx.ReadError("connection reset")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Dropping())

    with pytest.raises(LLMConnectionError):
        run(adapter(handler))


# ----- fallback models: only before the first token ---------------------------------------


def rate_limit_event() -> str:
    return f"data: {json.dumps({'error': {'code': 429, 'message': 'slow down'}})}\n\n"


def test_the_fallback_model_is_used_when_the_first_fails_before_any_token() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        models.append(model)
        if model == "primary/model":
            return sse(rate_limit_event())
        return sse(chunk("from fallback", finish="stop"), DONE)

    deltas, response = run(adapter(handler, fallbacks=("fallback/model",)))

    assert models == ["primary/model", "fallback/model"]
    assert deltas == ["from fallback"] and response.content == "from fallback"


def test_a_429_http_status_also_falls_back_before_the_first_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == "primary/model":
            return httpx.Response(429, text="busy")
        return sse(chunk("ok", finish="stop"), DONE)

    assert run(adapter(handler, fallbacks=("fallback/model",)))[1].content == "ok"


def test_there_is_no_fallback_once_a_token_was_delivered() -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)["model"])
        return sse(chunk("partial "), rate_limit_event())

    got: list[str] = []
    with pytest.raises(LLMRateLimitError):
        consume_stream(
            adapter(handler, fallbacks=("fallback/model",)).stream(messages()), got.append
        )

    assert models == ["primary/model"]  # the fallback was never asked
    assert got == ["partial "]  # and nothing of a second model was spliced on


def test_all_models_rate_limited_before_a_token_raises_the_rate_limit() -> None:
    with pytest.raises(LLMRateLimitError, match="all configured models"):
        run(adapter(lambda r: sse(rate_limit_event()), fallbacks=("fallback/model",)))


# ----- the parser and the provider default ------------------------------------------------


def test_sse_lines_comments_fields_and_multiline_data() -> None:
    lines = [
        ": keep-alive",
        "event: message",
        "data:no-space",
        "",
        "data: first",
        "data: second",
        "id: 7",
        "",
        ": OPENROUTER PROCESSING",
        "",
        "data: unterminated",
    ]
    assert list(iter_sse_data(lines)) == ["no-space", "first\nsecond", "unterminated"]


def test_the_default_stream_yields_the_whole_text_once_then_the_response() -> None:
    fake = FakeLLMProvider(responses=['{"a": 1}'])
    items = list(fake.stream(messages()))
    assert items[0] == '{"a": 1}'
    assert isinstance(items[1], LLMResponse) and items[1].content == '{"a": 1}'
    assert len(items) == 2


def test_consume_stream_needs_a_final_response() -> None:
    with pytest.raises(LLMResponseFormatError):
        consume_stream(iter(["text only"]), lambda _: None)


def reasoning_chunk(text: str, key: str = "reasoning") -> str:
    body = {"id": "gen-1", "model": "deepseek/served", "choices": [{"delta": {key: text}}]}
    return f"data: {json.dumps(body)}\n\n"


@pytest.mark.parametrize("key", ["reasoning", "reasoning_content"])
def test_reasoning_before_the_answer_is_reported_but_is_not_part_of_the_answer(key: str) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: sse(
                COMMENT,
                reasoning_chunk("let me think", key),
                reasoning_chunk("some more", key),
                chunk("answer"),
                final_chunk({"prompt_tokens": 1, "completion_tokens": 2}),
                DONE,
            )
        )
    )
    adapter = OpenRouterAdapter("key", "deepseek/x", client=client)
    thinking: list[int] = []
    text: list[str] = []
    response = consume_stream(adapter.stream(messages()), text.append, thinking.append)
    assert thinking == [12, 9]
    assert text == ["answer"] and response.content == "answer"


def test_reasoning_alone_is_not_an_answer() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: sse(reasoning_chunk("hmm"), chunk("", finish="stop"), DONE)
        )
    )
    adapter = OpenRouterAdapter("key", "deepseek/x", client=client)
    with pytest.raises(LLMEmptyResponseError):
        consume_stream(adapter.stream(messages()), lambda _: None, lambda _: None)


def test_reasoning_is_ignored_when_no_one_listens() -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: sse(reasoning_chunk("hmm"), chunk("ok"), chunk("", finish="stop"), DONE)
        )
    )
    adapter = OpenRouterAdapter("key", "deepseek/x", client=client)
    assert consume_stream(adapter.stream(messages()), lambda _: None).content == "ok"
