"""E2E fixtures: gating, a real pipeline, cleanup and hygiene.

Gating: without GitLab env, Docker or the sandbox image the tests *skip* with the exact
reason, unless ``E2E_STRICT=1`` (env or ``.env``), in which case they *fail* so that a
skipped run can never be mistaken for a passing one. Every test also obeys the
disposable-repo guard (``E2E_ALLOWED_PROJECTS``).
"""

from __future__ import annotations

import os
import random
import shutil
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.engineering.composition import Components, build_components
from gtaf_factory.engineering.guard import assert_disposable_project, configured_allowlist
from gtaf_factory.engineering.models import ChangeSpec, ControlledChangeRequest, PipelineResult
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import PolicyViolationError
from gtaf_factory.sandbox import DockerCli
from gtaf_factory.sandbox.errors import SandboxError
from tests.e2e.helpers.cleanup import E2ECleanup
from tests.e2e.helpers.gitlab_probe import Probe

SANDBOX_CONTAINER_LABEL = "ai-factory.sandbox=true"
VALIDATION_WITH_NAMES = ["pytest", "-q", "-rA", "-p", "no:cacheprovider"]


class _StrictSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    e2e_strict: bool = False


def strict() -> bool:
    return _StrictSettings().e2e_strict


def unmet(reason: str) -> None:
    """A missing prerequisite: a hard failure in strict mode, a skip otherwise."""
    if strict():
        pytest.fail(f"E2E_STRICT=1 and a prerequisite is missing: {reason}", pytrace=False)
    pytest.skip(reason)


@dataclass(frozen=True)
class Prerequisites:
    settings: GitLabSettings
    workspace_root: Path


@pytest.fixture(scope="session")
def prerequisites() -> Prerequisites:
    try:
        settings = GitLabSettings()
    except Exception as exc:
        unmet(f"GitLab settings invalid ({type(exc).__name__})")
    missing = [
        name
        for name, value in (
            ("GITLAB_TARGET_PROJECT", settings.gitlab_target_project),
            ("GITLAB_READ_TOKEN", settings.gitlab_read_token.get_secret_value()),
            ("GITLAB_WRITE_TOKEN", settings.gitlab_write_token.get_secret_value()),
            ("GITLAB_MR_TOKEN", settings.gitlab_mr_token.get_secret_value()),
        )
        if not value
    ]
    if missing:
        unmet(f"GitLab environment not configured (missing {', '.join(missing)})")
    try:
        assert_disposable_project(settings.gitlab_target_project, configured_allowlist())
    except PolicyViolationError as exc:
        unmet(f"disposable-repo guard: {exc.message} ({settings.gitlab_target_project})")
    if shutil.which("git") is None:
        unmet("git is not installed")
    cli = DockerCli()
    try:
        cli.run(["info"])
    except SandboxError as exc:
        unmet(f"Docker daemon not reachable: {exc.message}")
    from gtaf_factory.sandbox import SandboxSettings

    image = SandboxSettings(factory_workspace_root=settings.factory_workspace_root).sandbox_image
    info = cli.inspect_image(image)
    if info is None:
        unmet(f"sandbox image {image} is not built (sandbox/build_image.sh)")
    labels = (info.get("Config") or {}).get("Labels") or {}
    if labels.get("ai-factory.sandbox.image") != "true":
        unmet(f"sandbox image {image} lacks the ai-factory.sandbox.image=true label")
    default_redactor.register(settings.gitlab_read_token)
    default_redactor.register(settings.gitlab_write_token)
    default_redactor.register(settings.gitlab_mr_token)
    return Prerequisites(settings=settings, workspace_root=Path(settings.factory_workspace_root))


@pytest.fixture(scope="session")
def settings(prerequisites: Prerequisites) -> GitLabSettings:
    return prerequisites.settings


@pytest.fixture(scope="session")
def probe(settings: GitLabSettings) -> Probe:
    return Probe(settings)


@pytest.fixture
def components(prerequisites: Prerequisites) -> Components:
    return build_components(settings=prerequisites.settings)


@pytest.fixture
def cleanup(probe: Probe) -> Iterator[E2ECleanup]:
    helper = E2ECleanup(probe)
    yield helper
    leftovers = helper.run()
    assert not leftovers, (
        "cleanup left artifacts behind (remove them with "
        "`python -m tests.e2e.helpers.sweep_smoke_artifacts --apply`): " + "; ".join(leftovers)
    )


_story_lock = threading.Lock()
_used_story_numbers: set[int] = set()


def unique_story_id() -> str:
    with _story_lock:
        while True:
            number = random.randint(0, 99999)
            if number not in _used_story_numbers:
                _used_story_numbers.add(number)
                return f"US-9{number:05d}"


@pytest.fixture
def story_id() -> str:
    return unique_story_id()


def make_request(story: str | None = None, **overrides: Any) -> ControlledChangeRequest:
    story = story or unique_story_id()
    values: dict[str, Any] = {
        "workflow_id": f"e2e-{story[3:]}",
        "story_id": story,
        "title": "smoke-check",
        "change": ChangeSpec(),
        "validation_command": list(VALIDATION_WITH_NAMES),
    }
    values.update(overrides)
    return ControlledChangeRequest(**values)


RunFn = Callable[..., PipelineResult]


@pytest.fixture
def make_components(prerequisites: Prerequisites) -> Callable[..., Components]:
    """Build real components with overrides (a different modifier, settings, allowlist...)."""

    def make(**kwargs: Any) -> Components:
        kwargs.setdefault("settings", prerequisites.settings)
        return build_components(**kwargs)

    return make


@pytest.fixture
def run_pipeline(components: Components, cleanup: E2ECleanup) -> RunFn:
    """Run a request through the real pipeline and track what it pushed for cleanup."""

    def run(
        story: str | None = None, *, via: Components | None = None, **overrides: Any
    ) -> PipelineResult:
        used = via or components
        result = used.pipeline.run(make_request(story, **overrides))
        cleanup.track_result(result)
        return result

    return run


# ----- hygiene: after every test no labelled containers and no leftover workspaces -----------


def labelled_containers() -> list[str]:
    rows = DockerCli().list_labelled(SANDBOX_CONTAINER_LABEL)
    return sorted(row.get("Names", "") for row in rows)


def workspace_dirs(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {str(p) for p in root.glob("*/*")}


@pytest.fixture(autouse=True)
def hygiene(prerequisites: Prerequisites) -> Iterator[None]:
    before = workspace_dirs(prerequisites.workspace_root)
    containers_before = labelled_containers()
    yield
    assert labelled_containers() == containers_before == [], "sandbox containers were left behind"
    leftover = workspace_dirs(prerequisites.workspace_root) - before
    assert not leftover, f"workspace directories were left behind: {sorted(leftover)}"


def assert_failed_cleanly(
    result: PipelineResult,
    components: Components,
    probe: Probe,
    *,
    base_before: str,
    step: str,
    category: str,
    rule_id: str | None = None,
) -> None:
    """The failure contract: nothing pushed, base unchanged, containers and workspace gone,
    and an audit event naming the failing step, category and (for policy) the rule."""
    assert result.verdict == "FAIL"
    assert result.failed_step == step, (result.failed_step, result.error_message)
    assert result.error_category == category, (result.error_category, result.error_message)
    if rule_id is not None:
        assert result.error_rule_id == rule_id
    assert result.pushed is False
    if result.branch:
        assert probe.branch_sha(result.branch) is None, "the branch must not exist on the remote"
    assert probe.branch_sha(result.base_branch or "main") == base_before
    assert result.criteria.get("containers_removed") is not False
    assert result.criteria.get("workspace_removed") is not False
    assert not [a for a in result.leftover_artifacts if a.kind in {"branch", "merge_request"}]
    failed = [
        e
        for e in components.sink.snapshot()
        if e.event_type == "pipeline.step_failed"
        and e.workflow_id == result.workflow_id
        and e.metadata.get("step") == step
    ]
    assert failed and failed[0].metadata["error_category"] == category
    if rule_id is not None:
        assert failed[0].metadata["rule_id"] == rule_id


def host_environ_without(*prefixes: str) -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(prefixes)}
