"""Reading an OpenAI-style chat-completions stream (Server-Sent Events), as OpenRouter sends it.

Format, per OpenRouter's streaming documentation:

* ``data: {json}`` lines, one event per blank line; ``data: [DONE]`` ends the stream;
* comment lines starting with ``:`` (for example ``: OPENROUTER PROCESSING``) are keep-alives and
  carry nothing;
* text arrives at ``choices[0].delta.content``; a chunk may carry none;
* the last chunk before ``[DONE]`` holds ``usage`` (token counts and, in ``usage.cost``, the cost in
  USD); it also repeats the ``finish_reason`` and may or may not have an empty ``choices``;
* an error after the HTTP 200 was sent comes as a chunk with a top-level ``error`` object
  (``{"code", "message"}``), usually with ``finish_reason: "error"``.

Pure functions over lines: no network, so the whole format is testable offline.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator

from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMEmptyResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestRejectedError,
    LLMResponseFormatError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.integrations.llm.types import LLMResponse, LLMThinking, LLMUsage


def reported_cost(usage_data: object) -> float | None:
    """``usage.cost`` as a non-negative number of USD, or None when it is missing or not one."""
    if not isinstance(usage_data, dict):
        return None
    cost = usage_data.get("cost")
    if isinstance(cost, bool) or not isinstance(cost, int | float) or cost != cost or cost < 0:
        return None
    return float(cost)


def iter_sse_data(lines: Iterable[str]) -> Iterator[str]:
    """The ``data`` payload of each event in a stream of text lines (line ends already removed).

    Comment lines and fields other than ``data`` (``event``, ``id``, ``retry``) are ignored. A
    last event not closed by a blank line is still delivered.
    """
    data: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line:
            if data:
                yield "\n".join(data)
                data = []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        if name == "data":
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


def stream_error(error: object) -> LLMProviderError:
    """The normalized exception for an ``error`` object that arrived inside the stream."""
    code: object = None
    message = "the provider reported an error"
    if isinstance(error, dict):
        code = error.get("code")
        message = str(error.get("message") or message)
    status = int(code) if isinstance(code, int | str) and str(code).isdigit() else None
    text = f"OpenRouter stream error: {message}"
    if status in (401, 403):
        return LLMAuthenticationError(text)
    if status == 429:
        return LLMRateLimitError(text)
    if status in (408, 504):
        return LLMTimeoutError(text)
    if status is not None and 400 <= status < 500:
        return LLMRequestRejectedError(text)
    return LLMServerError(text)


def _reasoning_chars(delta: object) -> int:
    """Size of the reasoning text in a delta (``reasoning``, or ``reasoning_content``)."""
    if not isinstance(delta, dict):
        return 0
    for key in ("reasoning", "reasoning_content"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            return len(value)
    return 0


def parse_chat_stream(
    payloads: Iterable[str], requested_model: str, provider_name: str
) -> Iterator[str | LLMThinking | LLMResponse]:
    """Yield the text deltas of one chat completion, then its final ``LLMResponse``.

    A model that reasons first also yields ``LLMThinking`` for each piece of reasoning, so a
    consumer can tell "working" from "stuck"; the reasoning is not part of the answer.

    Raises the normalized ``LLMProviderError`` for an error chunk, for garbage in the stream, for a
    stream that ends before its completion marker, and ``LLMEmptyResponseError`` for an answer
    with no text. A stream is complete only with ``[DONE]`` or a ``finish_reason``: a connection
    that simply stops is a failure, never a short answer.
    """
    parts: list[str] = []
    model = requested_model
    usage_data: object = None
    complete = False
    for payload in payloads:
        if payload.strip() == "[DONE]":
            complete = True
            break
        try:
            chunk = json.loads(payload)
        except ValueError as exc:
            raise LLMResponseFormatError(f"Unreadable chunk in the stream: {exc}") from exc
        if not isinstance(chunk, dict):
            continue
        if chunk.get("error"):
            raise stream_error(chunk["error"])
        if isinstance(chunk.get("model"), str) and chunk["model"]:
            model = chunk["model"]
        if chunk.get("usage"):
            usage_data = chunk["usage"]
        choices = chunk.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        text = delta.get("content") if isinstance(delta, dict) else None
        reasoning = _reasoning_chars(delta)
        if reasoning:
            yield LLMThinking(reasoning)
        if isinstance(text, str) and text:
            parts.append(text)
            yield text
        finish = choice.get("finish_reason")
        if finish == "error":
            raise LLMServerError("OpenRouter ended the stream with an error.")
        if finish:
            complete = True

    if not complete:
        raise LLMServerError("The stream ended before the answer was complete.")
    content = "".join(parts)
    if not content.strip():
        raise LLMEmptyResponseError(f"OpenRouter returned an empty completion from '{model}'.")
    usage = usage_data if isinstance(usage_data, dict) else {}
    yield LLMResponse(
        content=content,
        model=model,
        provider=provider_name,
        usage=LLMUsage(
            input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens")
        ),
        estimated_cost_usd=reported_cost(usage),
    )
