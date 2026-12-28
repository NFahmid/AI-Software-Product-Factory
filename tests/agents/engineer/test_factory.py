from typing import Any

import pytest

from gtaf_factory.agents.engineer.factory import UnsupportedCodingHarnessError, get_harness
from gtaf_factory.agents.engineer.testing import FakeCodingHarness
from gtaf_factory.database.config import Settings
from gtaf_factory.integrations.opencode import OpenCodeHarness


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_default_setting_is_opencode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODING_HARNESS", raising=False)
    assert _settings().coding_harness == "opencode"


def test_fake_selected() -> None:
    assert isinstance(get_harness(_settings(coding_harness="fake")), FakeCodingHarness)


def test_opencode_selected() -> None:
    harness = get_harness(_settings(coding_harness="opencode", coding_executor="host"))
    assert isinstance(harness, OpenCodeHarness)


def test_value_is_case_and_whitespace_insensitive() -> None:
    assert isinstance(get_harness(_settings(coding_harness=" Fake ")), FakeCodingHarness)


def test_env_var_selects_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODING_HARNESS", "fake")
    assert isinstance(get_harness(_settings()), FakeCodingHarness)


@pytest.mark.parametrize("value", ["claude-code", "", "open code"])
def test_unknown_value_raises_clear_error(value: str) -> None:
    with pytest.raises(UnsupportedCodingHarnessError, match="opencode, fake"):
        get_harness(_settings(coding_harness=value))
