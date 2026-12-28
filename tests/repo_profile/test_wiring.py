"""When the repo profile step is built and when it is not (it is optional, never an error)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.cli.wiring import build_graph_deps
from gtaf_factory.database.config import Settings
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_profile.factory import build_repo_profile_service
from gtaf_factory.orchestrator.repo_profile.service import RepoProfileService
from tests.fakes.llm_provider import FakeLLMProvider

PROJECT = "group/project"


def gitlab(**overrides: Any) -> GitLabSettings:
    values: dict[str, Any] = {
        "gitlab_target_project": PROJECT,
        "gitlab_base_branch": "main",
        "gitlab_read_token": "r-token",
        "gitlab_write_token": "w-token",
        "gitlab_mr_token": "m-token",
    }
    values.update(overrides)
    return GitLabSettings(_env_file=None, **values)  # type: ignore[call-arg]


def engineering(allowed: str = PROJECT) -> EngineeringSettings:
    return EngineeringSettings(_env_file=None, engineering_allowed_projects=allowed)  # type: ignore[call-arg]


def build(db: Session, **overrides: Any) -> RepoProfileService | None:
    arguments: dict[str, Any] = {
        "config": Settings(repo_profile_enabled=True),
        "gitlab_settings": gitlab(),
        "engineering_settings": engineering(),
    }
    arguments.update(overrides)
    return build_repo_profile_service(db, lambda: FakeLLMProvider(), **arguments)


def test_it_is_built_when_everything_the_delivery_half_needs_is_set(db: Session) -> None:
    assert isinstance(build(db), RepoProfileService)


@pytest.mark.parametrize(
    "overrides",
    [
        {"config": Settings(repo_profile_enabled=False)},
        {"gitlab_settings": gitlab(gitlab_target_project="")},
        {"gitlab_settings": gitlab(gitlab_read_token="")},
        {"gitlab_settings": gitlab(gitlab_mr_token="")},
        {"gitlab_settings": gitlab(gitlab_base_branch="")},  # the base branch is never guessed
        {"engineering_settings": engineering("")},
        {"engineering_settings": engineering("other/project")},  # not allowed to be read either
    ],
    ids=[
        "switched-off",
        "no-project",
        "no-read-token",
        "no-mr-token",
        "no-base-branch",
        "empty-allow-list",
        "not-allow-listed",
    ],
)
def test_it_is_simply_not_built_otherwise(db: Session, overrides: dict[str, Any]) -> None:
    assert build(db, **overrides) is None


def test_the_llm_is_only_created_when_the_step_will_run(db: Session) -> None:
    created: list[int] = []

    def llm() -> FakeLLMProvider:
        created.append(1)
        return FakeLLMProvider()

    build_repo_profile_service(
        db,
        llm,
        config=Settings(repo_profile_enabled=False),
        gitlab_settings=gitlab(),
        engineering_settings=engineering(),
    )

    assert created == []  # an unset API key must not break a run that never profiles


def test_the_cli_wires_whatever_its_factory_returns_and_nothing_by_default(db: Session) -> None:
    sentinel = object()
    seen: list[Any] = []

    def factory(session: Session, llm_factory: Any) -> Any:
        seen.append((session, llm_factory))
        return sentinel

    base = {"llm_factory": lambda: FakeLLMProvider(), "targets": None}

    with_factory = build_graph_deps(
        SimpleNamespace(**base, repo_profile_factory=factory),  # type: ignore[arg-type]
        db,
    )
    without = build_graph_deps(
        SimpleNamespace(**base, repo_profile_factory=None),  # type: ignore[arg-type]
        db,
    )

    assert with_factory.repo_profile_service is sentinel
    assert seen[0][0] is db and seen[0][1] is base["llm_factory"]
    assert without.repo_profile_service is None
