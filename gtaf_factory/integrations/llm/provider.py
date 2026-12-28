"""``LLMProvider`` — the single abstraction every agent calls into.

Agents
depend on this interface only, never on a vendor SDK or a concrete
adapter's response shape. A concrete adapter (e.g. ``OpenRouterAdapter``)
implements it; tests use a fake implementation instead of a real network
call.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator

from gtaf_factory.integrations.llm.exceptions import LLMResponseFormatError
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMThinking


class LLMProvider(ABC):
    """Minimal chat-completion interface used by every agent."""

    @abstractmethod
    def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """Run one chat completion and return the normalized response.

        ``model`` overrides the provider's configured default (used e.g.
        by the Reviewer Agent's independent model). Raises a subclass of
        ``gtaf_factory.integrations.llm.exceptions.LLMProviderError`` on failure —
        never a provider-specific exception type.
        """

    def stream(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> Iterator[str | LLMThinking | LLMResponse]:
        """Like ``complete``, but yields the answer as it is generated.

        Yields text deltas (``str``), ``LLMThinking`` for reasoning that precedes the answer (only
        a provider that streams reasoning does), and, as the last item, the same ``LLMResponse``
        that ``complete`` would have returned (full content, model, provider, usage, cost). A
        failure part-way raises an ``LLMProviderError`` and the text already yielded is void:
        callers never splice the output of two attempts.

        This default does not stream: it calls ``complete`` and yields the whole text once, so
        every provider and every test double works unchanged.
        """
        response = self.complete(
            messages, model=model, temperature=temperature, max_tokens=max_tokens
        )
        if response.content:
            yield response.content
        yield response

    @abstractmethod
    def supports_structured_output(self) -> bool:
        """Whether this provider/model exposes native structured-output ("JSON mode").

        Informational only: the
        schema validation layer is the authority regardless of what this
        returns — callers must not skip validation based on this flag.
        """


def consume_stream(
    stream: Iterator[str | LLMThinking | LLMResponse],
    on_token: Callable[[str], None],
    on_thinking: Callable[[int], None] | None = None,
) -> LLMResponse:
    """Drain ``LLMProvider.stream``: pass every delta to ``on_token`` and return the final response.

    The returned response is the provider's own, and is what the caller validates and records,
    exactly as for ``complete``. ``on_thinking``, when given, receives the size of each piece of
    reasoning that arrives before the answer.
    """
    final: LLMResponse | None = None
    for item in stream:
        if isinstance(item, LLMResponse):
            final = item
        elif isinstance(item, LLMThinking):
            if on_thinking is not None:
                on_thinking(item.chars)
        else:
            on_token(item)
    if final is None:
        raise LLMResponseFormatError("The stream ended without a final response.")
    return final
