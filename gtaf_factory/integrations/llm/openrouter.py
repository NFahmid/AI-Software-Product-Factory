"""``OpenRouterAdapter`` — concrete ``LLMProvider`` for OpenRouter's chat-completions API.

OpenRouter exposes a standard OpenAI-compatible ``POST /chat/completions``
endpoint ("reachable over HTTPS; standard
chat-completions-style request/response shape"). This module is the only
place in the codebase that knows that shape or holds the API key at
runtime — it is read only here, never passed to or through agent code.
"""

import contextlib
from collections.abc import Callable, Iterator, Sequence

import httpx

from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMEmptyResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestRejectedError,
    LLMResponseFormatError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.streaming import iter_sse_data, parse_chat_stream, reported_cost
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMThinking, LLMUsage

_CHAT_COMPLETIONS_PATH = "/chat/completions"
_DEFAULT_TIMEOUT_SECONDS = 60.0


def _message(message: LLMMessage) -> dict[str, object]:
    """One chat message; with images, an OpenAI-style list of text and ``image_url`` parts."""
    text = scrub(message.content)
    if not message.images:
        return {"role": str(message.role), "content": text}
    parts: list[dict[str, object]] = [{"type": "text", "text": text}]
    parts += [{"type": "image_url", "image_url": {"url": image}} for image in message.images]
    return {"role": str(message.role), "content": parts}


class OpenRouterAdapter(LLMProvider):
    """Calls OpenRouter's chat-completions API over HTTPS via ``httpx``."""

    def __init__(
        self,
        api_key: str,
        default_model: str,
        fallback_models: Sequence[str] = (),
        base_url: str = "https://openrouter.ai/api/v1",
        timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
        client: httpx.Client | None = None,
        provider_name: str = "openrouter",
        wait_for_network: Callable[[str], bool] = wait_if_offline,
    ) -> None:
        # Called after a connection failure or a timeout. It waits for the machine to be online
        # again (growing backoff) and says whether to repeat the request; it returns False at once
        # when the machine is online, so a real provider problem is raised exactly as before.
        self._wait_for_network = wait_for_network
        # ``provider_name`` labels ``LLMResponse.provider``: the same chat-completions client
        # serves other OpenAI-style endpoints (see ``gtaf_factory.integrations.llm.factory``), and a review's
        # independence record must name the provider that really answered.
        self._provider_name = provider_name
        self._api_key = api_key
        self._default_model = default_model
        self._fallback_models = tuple(dict.fromkeys(fallback_models))
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        # Accepts an injected client for testing (e.g. httpx.Client with a
        # MockTransport) so no test in this repository ever makes a real
        # network call — see tests/test_openrouter_adapter.py.
        self._client = client

    def _payload(
        self,
        messages: list[LLMMessage],
        model: str,
        temperature: float,
        max_tokens: int | None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": model,
            # Whatever an agent put in a prompt, no token- or key-shaped string leaves the process.
            "messages": [_message(m) for m in messages],
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return payload

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        resolved_model = model or self._default_model
        payload = self._payload(messages, resolved_model, temperature, max_tokens)

        last_error: LLMProviderError | None = None
        for candidate_model in self._candidate_models(resolved_model):
            payload["model"] = candidate_model
            try:
                response = self._post_waiting(payload)
                return self._parse_response(response, candidate_model, self._provider_name)
            except (LLMRateLimitError, LLMEmptyResponseError) as exc:
                # Both are per-model conditions (a busy model, or one that
                # returned no text), so the next fallback model may succeed.
                last_error = exc
                continue

        raise self._exhausted(last_error)

    def stream(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> Iterator[str | LLMThinking | LLMResponse]:
        """``complete`` as a stream of text deltas ending with the final ``LLMResponse``.

        The fallback models are tried exactly as in ``complete``, but only while nothing has been
        yielded: once a delta has gone out, a failure is raised as it is (the caller's retry policy
        starts a whole new attempt), because two models' outputs are never spliced.
        """
        resolved_model = model or self._default_model
        payload = self._payload(messages, resolved_model, temperature, max_tokens)
        payload["stream"] = True

        last_error: LLMProviderError | None = None
        for candidate_model in self._candidate_models(resolved_model):
            payload["model"] = candidate_model
            while True:
                yielded = False
                try:
                    for item in self._stream_one(payload, candidate_model):
                        yielded = yielded or isinstance(item, str)
                        yield item
                    return
                except (LLMConnectionError, LLMTimeoutError):
                    # The wait happens either way, so that the caller's own retry, which starts a
                    # whole new attempt after text was already yielded, finds the network back.
                    waited = self._wait_for_network("language model request")
                    if yielded or not waited:
                        raise
                    # Nothing reached the caller yet: the same request can simply be asked again.
                except (LLMRateLimitError, LLMEmptyResponseError) as exc:
                    if yielded:
                        raise
                    last_error = exc
                    break

        raise self._exhausted(last_error)

    def _post_waiting(self, payload: dict[str, object]) -> httpx.Response:
        """``_post``, asked again for as long as the machine is offline."""
        while True:
            try:
                return self._post(payload)
            except (LLMConnectionError, LLMTimeoutError):
                if not self._wait_for_network("language model request"):
                    raise

    @staticmethod
    def _exhausted(last_error: LLMProviderError | None) -> LLMProviderError:
        if isinstance(last_error, LLMEmptyResponseError):
            return LLMEmptyResponseError(
                "OpenRouter returned an empty completion for all configured models."
            )
        return LLMRateLimitError(
            "OpenRouter rate limit exceeded for all configured models.",
            retry_after=getattr(last_error, "retry_after", None),
        )

    def _stream_one(
        self, payload: dict[str, object], model: str
    ) -> Iterator[str | LLMThinking | LLMResponse]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        url = f"{self._base_url}{_CHAT_COMPLETIONS_PATH}"
        with contextlib.ExitStack() as stack:
            try:
                client = self._client or stack.enter_context(
                    httpx.Client(timeout=self._timeout_seconds)
                )
                response = stack.enter_context(
                    client.stream(
                        "POST", url, json=payload, headers=headers, timeout=self._timeout_seconds
                    )
                )
                if response.status_code >= 400:
                    response.read()  # the error text is needed by _raise_for_status
                self._raise_for_status(response)
                # The status and headers are in; from here on a failure can only come while reading.
                yield from parse_chat_stream(
                    iter_sse_data(response.iter_lines()), model, self._provider_name
                )
            except httpx.TimeoutException as exc:
                raise LLMTimeoutError(f"OpenRouter stream timed out: {exc}") from exc
            except httpx.HTTPError as exc:
                raise LLMConnectionError(f"OpenRouter stream failed: {exc}") from exc

    def _candidate_models(self, requested_model: str) -> tuple[str, ...]:
        return tuple(dict.fromkeys((requested_model, *self._fallback_models)))

    def supports_structured_output(self) -> bool:
        # OpenRouter's native "JSON mode" support varies per underlying
        # model and is not something this adapter can reliably introspect
        # without an extra API call. Conservatively reports False so no
        # caller is tempted to skip schema validation based on this flag
        # (validation is authoritative
        # regardless of what the provider returns).
        return False

    def _post(self, payload: dict[str, object]) -> httpx.Response:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            if self._client is not None:
                response = self._client.post(
                    f"{self._base_url}{_CHAT_COMPLETIONS_PATH}",
                    json=payload,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
            else:
                with httpx.Client(timeout=self._timeout_seconds) as client:
                    response = client.post(
                        f"{self._base_url}{_CHAT_COMPLETIONS_PATH}",
                        json=payload,
                        headers=headers,
                    )
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(f"OpenRouter request timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise LLMConnectionError(f"OpenRouter request failed: {exc}") from exc

        self._raise_for_status(response)
        return response

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.status_code == 401 or response.status_code == 403:
            raise LLMAuthenticationError(
                f"OpenRouter rejected the configured API key (HTTP {response.status_code})."
            )
        if response.status_code == 429:
            raise LLMRateLimitError(
                "OpenRouter rate limit exceeded.",
                retry_after=_retry_after_seconds(response.headers.get("Retry-After")),
            )
        if response.status_code >= 500:
            raise LLMServerError(f"OpenRouter server error (HTTP {response.status_code}).")
        if response.status_code >= 400:
            raise LLMRequestRejectedError(
                f"OpenRouter request rejected (HTTP {response.status_code}): {response.text}"
            )

    @staticmethod
    def _parse_response(
        response: httpx.Response, requested_model: str, provider_name: str = "openrouter"
    ) -> LLMResponse:
        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise LLMResponseFormatError(f"Could not parse OpenRouter response: {exc}") from exc
        # Some models answer with ``content: null`` (or only whitespace),
        # e.g. when all output went to a separate reasoning field. Passing
        # that on would break the ``LLMResponse.content: str`` contract.
        if not isinstance(content, str) or not content.strip():
            raise LLMEmptyResponseError(
                f"OpenRouter returned an empty completion from model '{requested_model}'."
            )

        usage_data = data.get("usage") or {}
        usage = LLMUsage(
            input_tokens=usage_data.get("prompt_tokens"),
            output_tokens=usage_data.get("completion_tokens"),
        )

        return LLMResponse(
            content=content,
            model=data.get("model", requested_model),
            provider=provider_name,
            usage=usage,
            # OpenRouter reports the cost of the call in ``usage.cost`` (USD). Used as given; absent
            # or malformed means None, never a guess.
            estimated_cost_usd=reported_cost(usage_data),
        )


def _retry_after_seconds(value: str | None) -> float | None:
    """A ``Retry-After`` header in delta-seconds (the HTTP-date form is not used by OpenRouter)."""
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if 0 <= seconds < 86_400 else None
