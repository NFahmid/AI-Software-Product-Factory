"""Builds the configured ``LLMProvider`` from application settings.

The only place that reads ``settings.llm_provider`` / ``settings.
openrouter_api_key`` to decide which adapter to construct, so agent code
never branches on provider name itself (docs/architecture.md §1.5).
"""

from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter
from gtaf_factory.integrations.llm.provider import LLMProvider


class UnsupportedLLMProviderError(Exception):
    """Raised when ``settings.llm_provider`` names a provider with no adapter."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(f"No LLMProvider adapter is registered for '{provider}'.")


class MissingLLMBaseUrlError(UnsupportedLLMProviderError):
    """Raised when ``openai_compatible`` is chosen without a base URL."""

    def __init__(self, provider: str) -> None:
        Exception.__init__(self, f"Provider '{provider}' needs a base URL (REVIEWER_LLM_BASE_URL).")
        self.provider = provider


def build_llm_provider(
    config: Settings = default_settings, *, model: str | None = None
) -> LLMProvider:
    """Construct the ``LLMProvider`` named by ``config.llm_provider``.

    ``model`` overrides ``config.llm_model`` (used for the Reviewer
    Agent's independently configured model; the PM Agent uses the default).
    """
    return _build_provider(
        config.llm_provider,
        model or config.llm_model,
        config,
        api_key=config.openrouter_api_key.get_secret_value(),
    )


def build_reviewer_llm_provider(config: Settings = default_settings) -> LLMProvider:
    """Construct the Reviewer Agent provider from its independent settings.

    Provider, model, API key and endpoint all come from the ``reviewer_llm_*`` settings, so the
    Reviewer can run on another provider with its own credentials without a code change. An
    empty ``reviewer_llm_api_key`` falls back to the provider's usual key.
    """
    return _build_provider(
        config.reviewer_llm_provider,
        config.reviewer_llm_model,
        config,
        api_key=(
            config.reviewer_llm_api_key.get_secret_value()
            or config.openrouter_api_key.get_secret_value()
        ),
        base_url=config.reviewer_llm_base_url,
    )


def build_visual_review_llm_provider(config: Settings = default_settings) -> LLMProvider:
    """The vision-capable provider of the visual UI check: OpenRouter, no fallback models (a
    text-only fallback would answer without having seen the screenshots)."""
    return OpenRouterAdapter(
        api_key=config.openrouter_api_key.get_secret_value(),
        default_model=config.visual_review_model,
    )


#: The provider names ``_build_provider`` understands (validated at startup, see
#: ``gtaf_factory.orchestrator.config_check``).
SUPPORTED_LLM_PROVIDERS = ("openrouter", "openai_compatible")


def _build_provider(
    provider: str, model: str, config: Settings, *, api_key: str, base_url: str = ""
) -> LLMProvider:
    provider_name = provider.lower()
    if provider_name == "openrouter":
        return OpenRouterAdapter(
            api_key=api_key,
            default_model=model,
            fallback_models=_parse_model_list(config.llm_fallback_models),
        )
    if provider_name == "openai_compatible":
        if not base_url.strip():
            raise MissingLLMBaseUrlError(provider)
        # Fallback models are OpenRouter model names: they mean nothing to another endpoint.
        return OpenRouterAdapter(
            api_key=api_key,
            default_model=model,
            base_url=base_url.strip(),
            provider_name=provider_name,
        )
    raise UnsupportedLLMProviderError(provider)


def _parse_model_list(models: str) -> list[str]:
    return [model.strip() for model in models.split(",") if model.strip()]
