"""Provider-agnostic request/response types for ``LLMProvider``.

Kept separate from any concrete adapter so agent code (``agents/``) can
type its calls against these shapes without importing a vendor SDK, per
docs/architecture.md §1.5 ("no application code depends on a specific
vendor SDK or response shape").
"""

from dataclasses import dataclass
from enum import StrEnum


class LLMRole(StrEnum):
    """Chat message role, following the standard chat-completions convention."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, slots=True)
class LLMMessage:
    """A single chat message in a completion request.

    ``images`` are ``data:image/png;base64,...`` URIs sent after the text (OpenAI-style
    ``image_url`` parts) to a vision-capable model; empty for every text-only agent.
    """

    role: LLMRole
    content: str
    images: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LLMUsage:
    """Token usage for one completion call.

    Fields are ``None`` when the provider response does not expose them
    — the adapter never invents token or cost values the provider does
    not expose.
    """

    input_tokens: int | None
    output_tokens: int | None


@dataclass(frozen=True, slots=True)
class LLMThinking:
    """Proof of life from a model that is reasoning before it answers.

    ``chars`` is the size of the reasoning text that just arrived. The text itself is never passed
    on or kept: it is not part of the answer, and only its arrival (and size) is worth showing.
    """

    chars: int


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """The result of one ``LLMProvider.complete()`` call."""

    content: str
    model: str
    provider: str
    usage: LLMUsage
    estimated_cost_usd: float | None = None
