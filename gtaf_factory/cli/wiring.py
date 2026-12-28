"""Building the services a stage needs: the same objects the API builds, plus an optional observer.

``api/routes/workflows.py`` builds a ``PMAgentService`` / ``DesignAgentService`` on the configured
language model and bundles them with the workflow and readiness services into ``GraphDeps``. This
does the same, with one addition: a ``ProgressSink`` so the CLI can show the answer as it streams.
Nothing else differs, and without a sink the services behave exactly as they do under the API.
"""

from __future__ import annotations

import socket
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.agents.design.agent import DesignAgent
from gtaf_factory.agents.investigator import InvestigatorAgent
from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.cli.app_sessions import app_status_of
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.local_copy_worker import ShotWorker
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.factory_common.review_viewer.server import ViewerServer
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.orchestrator.design.readiness import DesignReadinessService
from gtaf_factory.orchestrator.design.service import DesignAgentService
from gtaf_factory.orchestrator.graph.deps import GraphDeps
from gtaf_factory.orchestrator.investigation import InvestigationService
from gtaf_factory.orchestrator.local_copies.diffs import LocalCopyDiffs
from gtaf_factory.orchestrator.local_copies.models import LocalCopyConfig, LocalCopyUnavailableError
from gtaf_factory.orchestrator.local_copies.service import LocalCopyService
from gtaf_factory.orchestrator.local_copies.viewer_backend import LocalCopyViewerBackend
from gtaf_factory.orchestrator.pm.service import PMAgentService
from gtaf_factory.orchestrator.workflows.service import WorkflowService
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine.loader import default_workspace_root
from gtaf_factory.sandbox import DockerCli, DockerRunner, SandboxSettings, build_sandbox_policy
from gtaf_factory.sandbox.reaper import reap_run_containers
from gtaf_factory.validation_engine.config import PreviewConfig


def build_graph_deps(
    ctx: CliContext,
    db: Session,
    progress: ProgressSink | None = None,
    workflow_id: uuid.UUID | None = None,
) -> GraphDeps:
    """``workflow_id``: build for the repository that workflow belongs to (``gtaf_factory.cli.target``)."""
    llm_factory: Callable[[], LLMProvider] = ctx.llm_factory
    profile_kwargs: dict[str, object] = {}
    if ctx.targets is not None and workflow_id is not None:
        resolved = ctx.targets.for_workflow(db, workflow_id)
        profile_kwargs = resolved.profile_kwargs()
        if ctx.llm_for is not None and resolved.app is not ctx.settings:
            llm_for = ctx.llm_for

            def llm_factory() -> LLMProvider:
                return llm_for(resolved.app)

    if progress is not None:
        # The profile step reports each thing it does (clone, measure, model call, ...) to the same
        # view as the PM Agent, so the panel can say exactly what is happening.
        profile_kwargs = {**profile_kwargs, "progress": progress}
    llm = llm_factory()
    # None (the default in tests) or a builder that returns None: no repo profile, as before.
    profile_service = (
        ctx.repo_profile_factory(db, llm_factory, **profile_kwargs)
        if ctx.repo_profile_factory is not None
        else None
    )
    investigation = None
    enabled = getattr(getattr(ctx, "settings", None), "investigation_enabled", False)
    if (
        profile_service is not None
        and enabled
        and hasattr(profile_service, "gitlab")
        and hasattr(profile_service, "workspaces")
    ):
        # The Design stage reads the code the story is about first (same repository access as the
        # profile: a read-only shallow clone); without a profile service there is nothing to read.
        investigation = InvestigationService(
            profile_service.gitlab,  # type: ignore[arg-type]
            profile_service.workspaces,
            InvestigatorAgent(llm),
            progress=progress,
        )
    return GraphDeps(
        workflow_service=WorkflowService(db),
        pm_service=PMAgentService(db, PMAgent(llm), progress=progress),
        design_service=DesignAgentService(
            db, DesignAgent(llm), progress=progress, investigation=investigation
        ),
        design_readiness_service=DesignReadinessService(db),
        repo_profile_service=profile_service,
    )


def delivery_kwargs(ctx: CliContext, db: Session, workflow_id: uuid.UUID) -> dict[str, object]:
    """What ``ctx.delivery_factory`` needs to build for ``workflow_id``'s repository.

    Empty when the session has no target layer (tests): the factory then uses ``.env``.
    """
    if ctx.targets is None:
        return {}
    return ctx.targets.for_workflow(db, workflow_id).delivery_kwargs()


def local_copy_gitlab_provider(ctx: CliContext) -> Callable[[uuid.UUID | None], GitLabService]:
    """Builds the ``GitLabService`` of the repository a local copy belongs to (a saved connection,
    or ``.env`` for ``None``), on demand, so a missing credential only matters to the action that
    needs it."""

    def gitlab_for(connection_id: uuid.UUID | None) -> GitLabService:
        targets = ctx.targets
        if targets is None:
            raise LocalCopyUnavailableError("this session has no repository settings")
        with ctx.session() as db:
            resolved = targets.resolve(db, targets.target_for_connection(db, connection_id))
        gl = resolved.gitlab
        policy = PolicyEngine.from_directory(None, workspace_root=gl.factory_workspace_root)
        return GitLabService(gl, policy=policy)

    return gitlab_for


def build_local_copy_service(ctx: CliContext, config: LocalCopyConfig) -> LocalCopyService:
    """The local copy service of this session."""
    return LocalCopyService(ctx.session, config, gitlab_for=local_copy_gitlab_provider(ctx))


def _web_preview(config: PreviewConfig | None) -> PreviewConfig | None:
    """The running app and the before/after screenshots start a web server and use a browser; a
    Flutter ``preview:`` (``kind: flutter``) is drawn by widget tests and is not theirs."""
    return config if config is not None and config.kind == "web" else None


def preview_config_for_project(ctx: CliContext, project_path: str) -> PreviewConfig | None:
    """The web ``preview:`` section of a repository's validation config (None: it has none)."""
    from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService

    with ctx.session() as db:
        try:
            return _web_preview(ValidationConfigService(db).load(project_path).preview)
        except Exception:  # noqa: BLE001 - no config: no app
            return None


def _preview_config_of(ctx: CliContext, workflow_id: uuid.UUID) -> PreviewConfig | None:
    """The ``preview:`` section of the validation config of the repository a workflow ran on."""
    from gtaf_factory.cli.stages import engineering_run
    from gtaf_factory.orchestrator.validation_configs.service import ValidationConfigService

    with ctx.session() as db:
        run = engineering_run(db, workflow_id, None) or {}
        name = (run.get("repository") or {}).get("name")
        if not isinstance(name, str) or not name:
            return None
        try:
            return _web_preview(ValidationConfigService(db).load(name).preview)
        except Exception:  # noqa: BLE001 - no config: no screenshots
            return None


def build_shot_worker(ctx: CliContext, config: LocalCopyConfig) -> ShotWorker:
    """The background worker for before/after screenshots: the preview image, the same runner and
    proxy settings the visual check uses, and the local copy service that stores the result."""
    from gtaf_factory.agents.visual_review.describe import VisualDescribeAgent
    from gtaf_factory.integrations.llm.factory import build_visual_review_llm_provider
    from gtaf_factory.orchestrator.local_copies.shots.describe import VisionShotDescriber
    from gtaf_factory.orchestrator.local_copies.shots.service import ShotService

    app = ctx.settings
    root = str(default_workspace_root())
    engine = PolicyEngine.from_directory(None, workspace_root=root)
    cli = DockerCli(
        timeout_seconds=build_sandbox_policy(
            engine, SandboxSettings(factory_workspace_root=root)
        ).cli_timeout_seconds
    )
    runner = DockerRunner(
        engine,
        cli=cli,
        settings=SandboxSettings(
            factory_workspace_root=root,
            sandbox_proxy_network=app.preview_proxy_network,
            sandbox_proxy_url=app.preview_proxy_url,
            sandbox_npm_registry=app.preview_npm_registry_url or None,
            sandbox_image_allowed_prefixes="ai-factory-preview:",
        ),
    )
    describer = None
    if app.openrouter_api_key.get_secret_value():  # a model that can read images
        describer = VisionShotDescriber(
            ctx.session,
            VisualDescribeAgent(
                build_visual_review_llm_provider(app), temperature=app.visual_review_temperature
            ),
            model=app.visual_review_model,
        )
    service = ShotService(
        ctx.session,
        config,
        copies=build_local_copy_service(ctx, config),
        host=socket.gethostname(),
        gitlab_for=local_copy_gitlab_provider(ctx),
        workspaces=WorkspaceManager(root),
        runner=runner,
        image=app.preview_sandbox_image,
        preview_config_for=lambda workflow_id: _preview_config_of(ctx, workflow_id),
        describer=describer,
    )
    return ShotWorker(
        service,
        reap=lambda workflow_id: reap_run_containers(cli, str(workflow_id), "shots-"),
    )


class AppSessionsUnavailable(Exception):
    """The running app cannot be offered on this machine; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def build_app_sessions(ctx: CliContext, config: LocalCopyConfig) -> Any:
    """The running-app sessions of this CLI: the preview image's runner (the same proxy settings as
    the visual check, for installing), the local copy root as the one extra place a session may
    mount from, and the start-up check. Raises ``AppSessionsUnavailable`` when the check fails: the
    feature then stays off and says why once."""
    from gtaf_factory.cli.app_sessions import AppSessions
    from gtaf_factory.sandbox.session_check import preview_session_problem

    app = ctx.settings
    root = str(default_workspace_root())
    engine = PolicyEngine.from_directory(None, workspace_root=root)
    settings = SandboxSettings(
        factory_workspace_root=root,
        sandbox_proxy_network=app.preview_proxy_network,
        sandbox_proxy_url=app.preview_proxy_url,
        sandbox_npm_registry=app.preview_npm_registry_url or None,
        sandbox_image_allowed_prefixes="ai-factory-preview:",
        local_preview_app_enabled=True,
        local_copy_root_path=str(config.root),
        preview_session_max_seconds=app.preview_session_max_seconds,
        preview_session_idle_seconds=app.preview_session_idle_seconds,
        preview_gateway_image=app.preview_gateway_image,
        preview_serve_network=app.preview_serve_network,
        preview_gateway_egress_network=app.preview_gateway_egress_network,
    )
    cli = DockerCli(timeout_seconds=build_sandbox_policy(engine, settings).cli_timeout_seconds)
    runner = DockerRunner(engine, cli=cli, settings=settings)
    problem = preview_session_problem(cli, runner.policy)
    if problem is not None:
        raise AppSessionsUnavailable(problem)
    copies = build_local_copy_service(ctx, config)
    return AppSessions(
        runner=runner,
        cli=cli,
        image=app.preview_sandbox_image,
        root=config.root,
        preview_config_for=lambda project_path: preview_config_for_project(ctx, project_path),
        quarantine=copies.quarantine_copy,
    )


def build_viewer_server(ctx: CliContext, config: LocalCopyConfig | None) -> ViewerServer:
    """The review viewer's server (not started). With ``config`` it can show local copies; without
    (local copies are off) it shows only the stored diffs."""
    from gtaf_factory.cli.viewer import StoredDiffs

    host = socket.gethostname()
    diffs = LocalCopyDiffs(
        ctx.session,
        config,
        host=host,
        gitlab_for=local_copy_gitlab_provider(ctx),
        stored=StoredDiffs(ctx),
    )
    return ViewerServer(
        LocalCopyViewerBackend(
            ctx.session, diffs, host=host, app_status=lambda wf: app_status_of(ctx, wf)
        )
    )


def build_stack_onboarding(ctx: CliContext, db: Session, workflow_id: uuid.UUID) -> Any | None:
    """The stack onboarding service of the repository ``workflow_id`` belongs to (None: this
    session has no repository settings, no model, or cannot profile repositories)."""
    from gtaf_factory.agents.stack.agent import StackAgent
    from gtaf_factory.orchestrator.stacks.onboarding import StackOnboardingService
    from gtaf_factory.orchestrator.stacks.service import StackProposalService

    if ctx.repo_profile_factory is None:
        return None
    profile_kwargs: dict[str, object] = {}
    llm_factory: Callable[[], LLMProvider] = ctx.llm_factory
    if ctx.targets is not None:
        resolved = ctx.targets.for_workflow(db, workflow_id)
        profile_kwargs = resolved.profile_kwargs()
        if ctx.llm_for is not None and resolved.app is not ctx.settings:
            llm_for = ctx.llm_for

            def llm_factory() -> LLMProvider:
                return llm_for(resolved.app)

    profile = ctx.repo_profile_factory(db, llm_factory, **profile_kwargs)
    if profile is None:
        return None
    return StackOnboardingService(
        profile.gitlab, profile.workspaces, StackProposalService(db), StackAgent(llm_factory())
    )


def build_stack_sandbox(
    ctx: CliContext, db: Session, workflow_id: uuid.UUID
) -> tuple[DockerCli, DockerRunner, DockerRunner]:
    """The Docker CLI and the two runners (checks with no network; the install step through the
    install proxy) that verify a new stack. The policy is read again, so it knows the new stack's
    executables."""
    from gtaf_factory.integrations.gitlab.config import GitLabSettings

    resolved = ctx.targets.for_workflow(db, workflow_id) if ctx.targets is not None else None
    gl = resolved.gitlab if resolved is not None else GitLabSettings()
    app = resolved.app if resolved is not None else ctx.settings
    root = gl.factory_workspace_root
    engine = PolicyEngine.from_directory(None, workspace_root=root)
    settings = SandboxSettings(factory_workspace_root=root)
    cli = DockerCli(timeout_seconds=build_sandbox_policy(engine, settings).cli_timeout_seconds)
    runner = DockerRunner(engine, cli=cli, settings=settings)
    install_runner = DockerRunner(
        engine,
        cli=cli,
        settings=SandboxSettings(
            factory_workspace_root=root,
            sandbox_proxy_network=app.preview_proxy_network,
            sandbox_proxy_url=app.preview_proxy_url,
            sandbox_npm_registry=app.preview_npm_registry_url or None,
        ),
    )
    return cli, runner, install_runner
