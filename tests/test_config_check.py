"""The startup configuration check: every problem found at once, named, and no value leaked.

Each test runs in an empty directory (no ``.env``) with the whole environment given explicitly, so
the result never depends on the developer's own configuration.
"""

from __future__ import annotations

import io
import uuid
from contextlib import redirect_stderr
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gtaf_factory.engineering.demo_run import EXIT_CONFIG
from gtaf_factory.engineering.demo_run import main as demo_run_main
from gtaf_factory.orchestrator.config_check import (
    ConfigurationInvalid,
    check_configuration,
    require_valid_configuration,
)

SECRET = "SECRET-VALUE-" + "x" * 12  # a marker that must never appear in a message

GOOD = {
    "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5432/db",
    "LLM_PROVIDER": "openrouter",
    "LLM_MODEL": "some/model",
    "OPENROUTER_API_KEY": SECRET,
    "REVIEWER_LLM_PROVIDER": "openrouter",
    "REVIEWER_LLM_MODEL": "other/model",
    "CODING_HARNESS": "opencode",
    "OPENCODE_MODEL": "openrouter/some/model",
    "GITLAB_URL": "https://gitlab.example.com",
    "GITLAB_TARGET_PROJECT": "group/project",
    "GITLAB_BASE_BRANCH": "trunk",
    "GITLAB_READ_TOKEN": SECRET + "-r",
    "GITLAB_WRITE_TOKEN": SECRET + "-w",
    "GITLAB_MR_TOKEN": SECRET + "-m",
    "ENGINEERING_ALLOWED_PROJECTS": "group/project",
    "ENGINEERING_SANDBOX_IMAGE": "ai-factory-sandbox:9.9.9",
    "SANDBOX_IMAGE": "ai-factory-sandbox:9.9.9",
    "ENGINEERING_TEST_COMMAND": "node --test",
}


@pytest.fixture()
def configure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)  # no .env here
    for name in list(__import__("os").environ):
        if name in GOOD or name.startswith(("SANDBOX_", "GITLAB_", "ENGINEERING_", "REVIEWER_")):
            monkeypatch.delenv(name, raising=False)

    def apply(**overrides: str | None) -> None:
        for name, value in {**GOOD, **overrides}.items():
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, value)

    return apply


def errors(scope: str) -> dict[str, str]:
    return {p.setting: p.message for p in check_configuration(scope) if p.severity == "error"}  # type: ignore[arg-type]


def test_a_complete_configuration_has_no_problem_in_either_scope(configure) -> None:  # type: ignore[no-untyped-def]
    configure()
    assert errors("api") == {} and errors("delivery") == {}
    assert require_valid_configuration("delivery") == []


@pytest.mark.parametrize(
    ("override", "setting"),
    [
        ({"DATABASE_URL": "not a url"}, "DATABASE_URL"),
        ({"DATABASE_URL": "mysql://u:p@h/db"}, "DATABASE_URL"),
        ({"LLM_PROVIDER": "nope"}, "LLM_PROVIDER"),
        ({"REVIEWER_LLM_PROVIDER": "nope"}, "REVIEWER_LLM_PROVIDER"),
        ({"LLM_MODEL": " "}, "LLM_MODEL"),
        ({"OPENCODE_MODEL": ""}, "OPENCODE_MODEL"),
        ({"OPENROUTER_API_KEY": ""}, "OPENROUTER_API_KEY"),
        ({"CODING_HARNESS": "mystery"}, "CODING_HARNESS"),
        ({"PM_MAX_VALIDATION_RETRIES": "-1"}, "PM_MAX_VALIDATION_RETRIES"),
        (
            {"REVIEWER_LLM_PROVIDER": "openai_compatible", "REVIEWER_LLM_BASE_URL": ""},
            "REVIEWER_LLM_BASE_URL",
        ),
    ],
)
def test_the_api_scope_names_each_bad_setting(configure, override, setting) -> None:  # type: ignore[no-untyped-def]
    configure(**override)
    assert setting in errors("api")


@pytest.mark.parametrize(
    ("override", "setting"),
    [
        ({"GITLAB_READ_TOKEN": None}, "GITLAB_READ_TOKEN"),
        ({"GITLAB_WRITE_TOKEN": None}, "GITLAB_WRITE_TOKEN"),
        ({"GITLAB_MR_TOKEN": None}, "GITLAB_MR_TOKEN"),
        ({"GITLAB_TARGET_PROJECT": None}, "GITLAB_TARGET_PROJECT"),
        ({"GITLAB_BASE_BRANCH": None}, "GITLAB_BASE_BRANCH"),
        ({"ENGINEERING_ALLOWED_PROJECTS": ""}, "ENGINEERING_ALLOWED_PROJECTS"),
        ({"ENGINEERING_ALLOWED_PROJECTS": "other/project"}, "ENGINEERING_ALLOWED_PROJECTS"),
        ({"ENGINEERING_SANDBOX_IMAGE": "evil/image:1"}, "ENGINEERING_SANDBOX_IMAGE"),
        ({"ENGINEERING_TEST_COMMAND": "'unclosed"}, "ENGINEERING_TEST_COMMAND"),
        ({"GITLAB_URL": "http://gitlab.example.com"}, "GITLAB_URL"),  # plain http, not loopback
    ],
)
def test_the_delivery_scope_names_each_bad_setting(configure, override, setting) -> None:  # type: ignore[no-untyped-def]
    configure(**override)
    assert errors("api") == {}  # the API does not need GitLab
    assert setting in errors("delivery")


def test_all_problems_are_reported_together_not_one_at_a_time(configure) -> None:  # type: ignore[no-untyped-def]
    configure(GITLAB_BASE_BRANCH=None, GITLAB_MR_TOKEN=None, LLM_PROVIDER="nope")
    with pytest.raises(ConfigurationInvalid) as raised:
        require_valid_configuration("delivery")
    named = {p.setting for p in raised.value.problems}
    assert {"GITLAB_BASE_BRANCH", "GITLAB_MR_TOKEN", "LLM_PROVIDER"} <= named
    assert "GITLAB_BASE_BRANCH" in str(raised.value)


def test_no_value_ever_appears_in_a_message(configure) -> None:  # type: ignore[no-untyped-def]
    configure(LLM_PROVIDER="nope", GITLAB_BASE_BRANCH=None, ENGINEERING_ALLOWED_PROJECTS="x/y")
    with pytest.raises(ConfigurationInvalid) as raised:
        require_valid_configuration("delivery")
    assert SECRET not in str(raised.value)
    assert all(SECRET not in str(p) for p in raised.value.problems)


def test_an_obsolete_setting_is_a_warning_not_an_error(configure) -> None:  # type: ignore[no-untyped-def]
    configure(MAX_CORRECTION_ITERATIONS="3")
    problems = check_configuration("api")
    assert [(p.setting, p.severity) for p in problems] == [("MAX_CORRECTION_ITERATIONS", "warning")]
    assert require_valid_configuration("api")[0].setting == "MAX_CORRECTION_ITERATIONS"


def test_the_api_refuses_to_start_on_a_bad_configuration(configure) -> None:  # type: ignore[no-untyped-def]
    from gtaf_factory.api.main import app

    configure(LLM_PROVIDER="nope", OPENROUTER_API_KEY="")
    with pytest.raises(ConfigurationInvalid) as raised, TestClient(app):
        pass
    assert {"LLM_PROVIDER", "REVIEWER_LLM_API_KEY"} <= {p.setting for p in raised.value.problems}


def test_the_delivery_driver_stops_with_a_clear_message_before_touching_anything(configure) -> None:  # type: ignore[no-untyped-def]
    configure(GITLAB_BASE_BRANCH=None)
    captured = io.StringIO()

    with redirect_stderr(captured):
        code = demo_run_main(["--workflow-id", str(uuid.uuid4()), "--allow-push"])

    assert code == EXIT_CONFIG
    assert "GITLAB_BASE_BRANCH" in captured.getvalue()
    assert SECRET not in captured.getvalue()
