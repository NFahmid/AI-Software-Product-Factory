import pytest
from pydantic import SecretStr

from gtaf_factory.database.config import Settings
from gtaf_factory.integrations.llm.factory import (
    MissingLLMBaseUrlError,
    UnsupportedLLMProviderError,
    build_llm_provider,
    build_reviewer_llm_provider,
)
from gtaf_factory.integrations.llm.openrouter import OpenRouterAdapter


@pytest.fixture
def config() -> Settings:
    return Settings(
        _env_file=None,
        openrouter_api_key="test-key",
        llm_model="qwen/default:free",
        llm_fallback_models="qwen/fallback:free, deepseek/fallback:free",
        reviewer_llm_model="deepseek/reviewer:free",
    )


def test_default_factory_uses_default_model(config: Settings) -> None:
    provider = build_llm_provider(config)

    assert isinstance(provider, OpenRouterAdapter)
    assert provider._default_model == "qwen/default:free"
    assert provider._fallback_models == (
        "qwen/fallback:free",
        "deepseek/fallback:free",
    )


def test_reviewer_factory_uses_independent_model(config: Settings) -> None:
    provider = build_reviewer_llm_provider(config)

    assert isinstance(provider, OpenRouterAdapter)
    assert provider._default_model == "deepseek/reviewer:free"
    assert provider._default_model != config.llm_model


def test_default_factory_supports_explicit_model_override(config: Settings) -> None:
    provider = build_llm_provider(config, model="qwen/override:free")

    assert isinstance(provider, OpenRouterAdapter)
    assert provider._default_model == "qwen/override:free"


def test_factory_rejects_unsupported_provider(config: Settings) -> None:
    config.llm_provider = "unsupported"

    with pytest.raises(UnsupportedLLMProviderError):
        build_llm_provider(config)


def test_reviewer_factory_rejects_unsupported_provider(config: Settings) -> None:
    config.reviewer_llm_provider = "unsupported"

    with pytest.raises(UnsupportedLLMProviderError):
        build_reviewer_llm_provider(config)


# ----- the Reviewer's own provider, key and endpoint -----------------------


def test_reviewer_uses_its_own_api_key_when_set(config: Settings) -> None:
    config.reviewer_llm_api_key = SecretStr("reviewer-key")

    reviewer = build_reviewer_llm_provider(config)
    default = build_llm_provider(config)

    assert isinstance(reviewer, OpenRouterAdapter) and isinstance(default, OpenRouterAdapter)
    assert reviewer._api_key == "reviewer-key"
    assert default._api_key == "test-key"  # the Engineering/PM side is untouched


def test_reviewer_falls_back_to_the_default_key_when_it_has_none(config: Settings) -> None:
    provider = build_reviewer_llm_provider(config)

    assert isinstance(provider, OpenRouterAdapter)
    assert provider._api_key == "test-key"


def test_reviewer_can_use_another_openai_compatible_provider_without_code_changes(
    config: Settings,
) -> None:
    config.reviewer_llm_provider = "openai_compatible"
    config.reviewer_llm_api_key = SecretStr("other-key")
    config.reviewer_llm_base_url = "https://llm.example.test/v1/"
    config.reviewer_llm_model = "vendor/other-model"

    provider = build_reviewer_llm_provider(config)

    assert isinstance(provider, OpenRouterAdapter)
    assert provider._base_url == "https://llm.example.test/v1"
    assert provider._api_key == "other-key"
    assert provider._default_model == "vendor/other-model"
    assert provider._provider_name == "openai_compatible"
    assert provider._fallback_models == ()  # OpenRouter model names mean nothing to it


def test_openai_compatible_without_a_base_url_is_refused(config: Settings) -> None:
    config.reviewer_llm_provider = "openai_compatible"

    with pytest.raises(MissingLLMBaseUrlError, match="REVIEWER_LLM_BASE_URL"):
        build_reviewer_llm_provider(config)


def test_the_main_llm_is_not_affected_by_the_reviewer_endpoint(config: Settings) -> None:
    config.reviewer_llm_base_url = "https://llm.example.test/v1"

    provider = build_llm_provider(config)

    assert isinstance(provider, OpenRouterAdapter)
    assert provider._base_url == "https://openrouter.ai/api/v1"
