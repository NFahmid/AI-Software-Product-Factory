"""LLM provider integration.

See ``gtaf_factory.integrations.llm.provider.LLMProvider`` for the abstraction every
agent calls into, and ``gtaf_factory.integrations.llm.factory.build_llm_provider`` for
constructing the configured adapter from application settings.
"""

from gtaf_factory.integrations.llm.exceptions import (
    LLMAuthenticationError,
    LLMConnectionError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRequestRejectedError,
    LLMResponseFormatError,
    LLMServerError,
    LLMTimeoutError,
)
from gtaf_factory.integrations.llm.factory import (
    UnsupportedLLMProviderError,
    build_llm_provider,
    build_reviewer_llm_provider,
)
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole, LLMUsage

__all__ = [
    "LLMAuthenticationError",
    "LLMConnectionError",
    "LLMMessage",
    "LLMProvider",
    "LLMProviderError",
    "LLMRequestRejectedError",
    "LLMRateLimitError",
    "LLMResponse",
    "LLMResponseFormatError",
    "LLMRole",
    "LLMServerError",
    "LLMTimeoutError",
    "LLMUsage",
    "OpenRouterAdapter",
    "UnsupportedLLMProviderError",
    "build_llm_provider",
    "build_reviewer_llm_provider",
]
