"""A deterministic ``LLMProvider`` test double.

Used throughout the PM Agent test suite so no test depends on a live LLM
call: the main automated test suite never depends on live LLM calls. Returns a queued sequence of responses,
one per ``complete()`` call, so a test can script a
fail-then-succeed retry scenario deterministically (see Test 7 in
tests/test_pm_agent_service.py).
"""

from collections.abc import Iterator
from dataclasses import dataclass, field

from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMUsage


@dataclass
class FakeLLMProvider(LLMProvider):
    """Replays a queued list of responses (or raises a queued exception)."""

    responses: list[str | BaseException] = field(default_factory=list)
    model_name: str = "fake/test-model"
    provider_name: str = "fake"
    input_tokens: int | None = 42
    output_tokens: int | None = 17
    estimated_cost_usd: float | None = None
    # With a size, ``stream`` yields the answer in pieces of that many characters (like a real
    # stream); without, it keeps the provider default (the whole text once).
    stream_chunk_size: int | None = None
    stream_calls: int = field(default=0, init=False)
    calls: list[list[LLMMessage]] = field(default_factory=list, init=False)
    temperatures: list[float] = field(default_factory=list, init=False)

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.calls.append(messages)
        self.temperatures.append(temperature)
        if not self.responses:
            raise LLMProviderError("FakeLLMProvider has no more queued responses.")

        next_item = self.responses.pop(0)
        if isinstance(next_item, BaseException):
            raise next_item

        return LLMResponse(
            content=next_item,
            model=model or self.model_name,
            provider=self.provider_name,
            usage=LLMUsage(input_tokens=self.input_tokens, output_tokens=self.output_tokens),
            estimated_cost_usd=self.estimated_cost_usd,
        )

    def stream(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> Iterator[str | LLMResponse]:
        self.stream_calls += 1
        if self.stream_chunk_size is None:
            yield from super().stream(
                messages, model=model, temperature=temperature, max_tokens=max_tokens
            )
            return
        response = self.complete(
            messages, model=model, temperature=temperature, max_tokens=max_tokens
        )
        size = self.stream_chunk_size
        for start in range(0, len(response.content), size):
            yield response.content[start : start + size]
        yield response

    def supports_structured_output(self) -> bool:
        return False
