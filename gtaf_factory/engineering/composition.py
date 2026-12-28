"""Wires the real services into a ``ControlledChangePipeline`` (CLI and E2E tests)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gtaf_factory.engineering.controlled_change import ControlledChangePipeline
from gtaf_factory.engineering.modifiers import Modifier, builtin_modifier
from gtaf_factory.engineering.report import CollectingAuditSink
from gtaf_factory.factory_common.audit import AuditSink
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.sandbox import DockerCli, DockerRunner, SandboxSettings, build_sandbox_policy


@dataclass
class Components:
    pipeline: ControlledChangePipeline
    settings: GitLabSettings
    engine: PolicyEngine
    gitlab: GitLabService
    runner: DockerRunner
    cli: DockerCli
    workspaces: WorkspaceManager
    sink: CollectingAuditSink

    def secrets(self) -> list[str]:
        """Every credential value this process holds (for the secret scan)."""
        tokens = (
            self.settings.gitlab_read_token,
            self.settings.gitlab_write_token,
            self.settings.gitlab_mr_token,
        )
        return [t.get_secret_value() for t in tokens if t.get_secret_value()]


def build_components(
    *,
    settings: GitLabSettings | None = None,
    sandbox_settings: SandboxSettings | None = None,
    audit_sink: AuditSink | None = None,
    policy_dir: Path | str | None = None,
    online_selfcheck: bool = False,
    modifier: Modifier = builtin_modifier,
    allowed_projects: Any = None,
    **sandbox_policy_overrides: Any,
) -> Components:
    """The real GitLab service, Docker runner and policy engine, all sharing one audit sink
    and one workspace root (``FACTORY_WORKSPACE_ROOT``)."""
    settings = settings or GitLabSettings()
    sandbox_settings = sandbox_settings or SandboxSettings(
        factory_workspace_root=settings.factory_workspace_root
    )
    sink = audit_sink if audit_sink is not None else CollectingAuditSink()
    engine = PolicyEngine.from_directory(
        policy_dir, audit_sink=sink, workspace_root=settings.factory_workspace_root
    )
    cli = DockerCli(
        timeout_seconds=build_sandbox_policy(engine, sandbox_settings).cli_timeout_seconds
    )
    gitlab = GitLabService(settings, policy=engine, audit_sink=sink)
    runner = DockerRunner(engine, audit_sink=sink, cli=cli, settings=sandbox_settings)
    workspaces = WorkspaceManager(settings.factory_workspace_root)
    pipeline = ControlledChangePipeline(
        gitlab,
        runner,
        engine,
        workspaces,
        sink,
        target_project=settings.gitlab_target_project,
        allowed_projects=allowed_projects,
        docker_cli=cli,
        modifier=modifier,
        online_selfcheck=online_selfcheck,
        bot_name=settings.gitlab_bot_name,
    )
    return Components(
        pipeline=pipeline,
        settings=settings,
        engine=engine,
        gitlab=gitlab,
        runner=runner,
        cli=cli,
        workspaces=workspaces,
        sink=sink if isinstance(sink, CollectingAuditSink) else CollectingAuditSink(),
    )
