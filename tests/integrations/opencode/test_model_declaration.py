"""The chosen model is declared to OpenCode, so a model newer than its bundled list still runs."""

from __future__ import annotations

import json

from gtaf_factory.integrations.opencode.env import (
    OPENCODE_CONFIG_VAR,
    OPENCODE_PERMISSIONS,
    opencode_config_env,
)


def _config(*args: str) -> dict:
    return json.loads(opencode_config_env(*args)[OPENCODE_CONFIG_VAR])


def test_the_chosen_model_is_declared_under_its_provider() -> None:
    config = _config("openrouter", "deepseek/deepseek-v4.1-flash-1214")
    assert config["provider"] == {
        "openrouter": {"models": {"deepseek/deepseek-v4.1-flash-1214": {}}}
    }
    assert config["permission"] == OPENCODE_PERMISSIONS


def test_without_a_model_only_the_permission_rules_are_sent() -> None:
    assert _config() == {"permission": OPENCODE_PERMISSIONS}
