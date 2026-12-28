"""Normalized LLM provider exceptions.

The adapter "normalizes provider
errors (rate limit, auth failure, server error) into a small set of
application-level exception types the orchestrator can react to
consistently" — callers (agents, the PM orchestration service) catch
these, never a provider-specific HTTP/SDK exception.
"""

from gtaf_factory.factory_common.redaction import scrub


class LLMProviderError(Exception):
    """Base class for every normalized LLM provider failure.

    The message is scrubbed when the error is built (token- and key-shaped strings, credentials in
    URLs), as the GitLab and sandbox errors do, so a provider's error text can never carry a secret
    into an audit event, a stored execution, a log line or an API response.
    """

    def __init__(self, message: str = "", *args: object) -> None:
        super().__init__(scrub(str(message)), *args)


class LLMAuthenticationError(LLMProviderError):
    """The provider rejected the configured API key/credentials."""


class LLMRateLimitError(LLMProviderError):
    """The provider is rate-limiting this key/account.

    ``retry_after`` is the provider's ``Retry-After`` hint in seconds, when it sent one.
    """

    def __init__(self, message: str = "", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMRequestRejectedError(LLMProviderError):
    """The provider refused this request (a 4xx other than auth and rate limit): asking again
    with the same request cannot help."""


class LLMTimeoutError(LLMProviderError):
    """The request did not complete within the configured timeout."""


class LLMServerError(LLMProviderError):
    """The provider returned a server-side (5xx) error."""


class LLMConnectionError(LLMProviderError):
    """The provider could not be reached (DNS, refused or reset connection, TLS)."""


class LLMResponseFormatError(LLMProviderError):
    """The provider response could not be parsed into an ``LLMResponse``."""


class LLMEmptyResponseError(LLMResponseFormatError):
    """The provider returned a well-formed response with no completion text."""
