""".yml is an alias of .yaml for a repository's validation config."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService
from gtaf_factory.validation_engine import ValidationConfigError, load_validation_config
from gtaf_factory.validation_engine.errors import AmbiguousValidationConfigError
from gtaf_factory.validation_engine.loader import config_path

CONFIG = """
checks:
  - name: test
    command: node --test
"""


def write(root: Path, name: str, text: str = CONFIG) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_a_yml_file_is_found_and_loaded_like_a_yaml_one(tmp_path: Path) -> None:
    written = write(tmp_path, "group/proj.yml")

    assert config_path("group/proj", tmp_path) == written
    assert load_validation_config("group/proj", config_dir=tmp_path).checks[0].name == "test"


def test_yaml_is_still_the_spelling_named_when_nothing_exists(tmp_path: Path) -> None:
    assert config_path("group/proj", tmp_path) == tmp_path / "group" / "proj.yaml"
    with pytest.raises(ValidationConfigError, match=r"proj\.yaml or proj\.yml"):
        load_validation_config("group/proj", config_dir=tmp_path)


def test_a_yaml_file_still_works(tmp_path: Path) -> None:
    written = write(tmp_path, "group/proj.yaml")

    assert config_path("group/proj", tmp_path) == written


def test_both_spellings_for_one_repository_is_an_error_not_a_guess(tmp_path: Path) -> None:
    write(tmp_path, "group/proj.yaml")
    write(tmp_path, "group/proj.yml")

    with pytest.raises(AmbiguousValidationConfigError, match="keep one"):
        config_path("group/proj", tmp_path)
    with pytest.raises(ValidationConfigError):
        load_validation_config("group/proj", config_dir=tmp_path)


def test_the_service_sees_a_yml_file_and_the_name_of_its_test_check(tmp_path: Path) -> None:
    write(
        tmp_path,
        "group/proj.yml",
        "checks:\n  - name: lint\n    command: ruff check .\n"
        "  - name: unit\n    kind: test\n    command: node --test\n",
    )
    service = ValidationConfigService(None, config_dir=tmp_path)  # type: ignore[arg-type]

    assert service.has_file("group/proj") is True
    assert service.test_check_name("group/proj") == "unit"
    argv, commands = service.effective_commands("group/proj") or ([], [])
    assert argv == ["node", "--test"] and commands == ["ruff check .", "node --test"]


def test_the_service_surfaces_two_files_instead_of_hiding_them(tmp_path: Path) -> None:
    write(tmp_path, "group/proj.yaml")
    write(tmp_path, "group/proj.yml")
    service = ValidationConfigService(None, config_dir=tmp_path)  # type: ignore[arg-type]

    with pytest.raises(AmbiguousValidationConfigError):
        service.has_file("group/proj")
