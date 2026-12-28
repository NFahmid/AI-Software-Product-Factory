"""Where an installed factory keeps its files, and how its settings files are read."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.factory_common import home


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (home.HOME_ENV, home.ENV_FILE_ENV, home.USER_ENV_FILE_ENV, "SHARED_ONLY", "BOTH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no stray ./.env


def test_the_home_variable_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(home.HOME_ENV, str(tmp_path / "shared"))
    assert home.factory_home() == (tmp_path / "shared").resolve()
    assert home.env_file_path() == (tmp_path / "shared").resolve() / ".env"


def test_a_checkout_is_its_own_home() -> None:
    root = home.source_root()
    assert root is not None and (root / "pyproject.toml").is_file()
    assert home.factory_home() == root


def test_the_env_file_is_found_in_the_working_directory_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(home.HOME_ENV, str(tmp_path / "shared"))
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    assert home.env_file_path() == (tmp_path / ".env").resolve()
    monkeypatch.setenv(home.ENV_FILE_ENV, str(tmp_path / "elsewhere.env"))
    assert home.env_file_path() == tmp_path / "elsewhere.env"


def test_a_personal_file_overrides_the_shared_one_and_the_process_overrides_both(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shared = tmp_path / "shared.env"
    personal = tmp_path / "personal.env"
    shared.write_text("SHARED_ONLY=s\nBOTH=shared\nKEPT=shared\n", encoding="utf-8")
    personal.write_text("BOTH=personal\n", encoding="utf-8")
    monkeypatch.setenv(home.ENV_FILE_ENV, str(shared))
    monkeypatch.setenv(home.USER_ENV_FILE_ENV, str(personal))
    monkeypatch.setenv("KEPT", "process")
    assert home.load_environment() == shared
    import os

    assert os.environ["SHARED_ONLY"] == "s"
    assert os.environ["BOTH"] == "personal"
    assert os.environ["KEPT"] == "process"
    for name in ("SHARED_ONLY", "BOTH"):
        monkeypatch.delenv(name)


def test_no_settings_file_is_not_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(home.HOME_ENV, str(tmp_path / "empty"))
    monkeypatch.setenv(home.USER_ENV_FILE_ENV, str(tmp_path / "nope.env"))
    assert home.load_environment() is None
