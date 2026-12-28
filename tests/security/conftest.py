"""Fixtures for the security suite: a GitLab service and a sandbox runner whose policy
engine records its audit events, built on the existing fakes (no network, no Docker)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.integrations.gitlab.api_client import GitLabClients
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox.docker_runner import DockerRunner
from gtaf_factory.sandbox.policies import SandboxPolicy
from tests.integrations.gitlab.unit.conftest import (  # noqa: F401 - fixtures re-exported
    FakeApi,
    FakeGitLab,
    RecordingSink,
    _reset_redactor,
    fake_gitlab,
    make_settings,
    remote,
)
from tests.policy_support import RecordingSink as PolicySink
from tests.policy_support import make_engine
from tests.sandbox.unit.conftest import FakeCli, FakeClock, Scenario, settings_from


@pytest.fixture
def policy_events() -> PolicySink:
    return PolicySink()


@pytest.fixture
def policy(policy_events: PolicySink) -> PolicyEngine:
    return make_engine(audit_sink=policy_events)


@pytest.fixture
def gitlab_events() -> RecordingSink:
    return RecordingSink()


def build_service(
    settings: Any, policy: PolicyEngine, state: FakeGitLab, sink: Any
) -> GitLabService:
    clients = GitLabClients(
        read=FakeApi("read", state), write=FakeApi("write", state), mr=FakeApi("mr", state)
    )
    return GitLabService(
        settings,
        policy=policy,
        audit_sink=sink,
        clients=clients,
        git_runner=GitRunner(timeout_seconds=60, allow_local_transport=True),
    )


@pytest.fixture
def secured_service(
    tmp_path: Path,
    fake_gitlab: FakeGitLab,  # noqa: F811 - the imported fixture, requested by name
    policy: PolicyEngine,
    gitlab_events: RecordingSink,
) -> GitLabService:
    return build_service(make_settings(tmp_path), policy, fake_gitlab, gitlab_events)


@pytest.fixture
def cloned_ws(tmp_path: Path, secured_service: GitLabService):
    ws = WorkspaceManager(tmp_path / "ws").create("wf-sec")
    secured_service.clone_repository(ws)
    yield ws
    ws.cleanup()


@pytest.fixture
def sandbox_root(tmp_path: Path) -> Path:
    root = tmp_path / "sbx-root"
    (root / "wf-sec" / "run" / "repo").mkdir(parents=True)
    return root


def sandbox_runner(
    policy: PolicyEngine, root: Path, scenario: Scenario | None = None, **policy_kw: Any
) -> tuple[DockerRunner, FakeCli]:
    clock = FakeClock()
    cli = FakeCli(scenario or Scenario(), clock)
    settings = settings_from(SandboxPolicy(workspace_root=root, **policy_kw))
    runner = DockerRunner(
        policy, audit_sink=RecordingSink(), cli=cli, clock=clock, settings=settings
    )
    return runner, cli
